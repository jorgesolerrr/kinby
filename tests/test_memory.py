import logging
import sqlite3
from contextlib import closing
from datetime import date
from functools import partial
from pathlib import Path
from uuid import UUID

import pytest

from kinby.core.events import EventLog
from kinby.memory import (
    Episode,
    Fact,
    GraphStore,
    Memory,
    MemoryHit,
    MemoryNodeError,
    NodeId,
    NodeNotFound,
    RecappedRun,
    RecappedTurn,
)
from tests.helpers import every_event

_THREAD_ID = UUID("11111111-1111-1111-1111-111111111111")
_TURN_ID = UUID("22222222-2222-2222-2222-222222222222")
_FORGOTTEN_ON = date(2026, 9, 28)


def _write_node(
    instance_path: Path,
    *,
    node_id: str,
    node_date: str,
    description: str,
    subjects: str,
    body: str,
    tools: str | None = None,
    turn: UUID | None = None,
) -> None:
    graph_path = instance_path / "memory" / "graph"
    graph_path.mkdir(parents=True, exist_ok=True)
    tools_line = f"tools: [{tools}]\n" if tools is not None else ""
    turn_line = f"turn: {turn}\n" if turn is not None else ""
    (graph_path / f"{node_id}.md").write_text(
        (
            "---\n"
            f"date: {node_date}\n"
            f"thread: {_THREAD_ID}\n"
            f"{turn_line}"
            f"description: {description}\n"
            f"subjects: [{subjects}]\n"
            f"{tools_line}"
            "---\n"
            f"{body}\n"
        ),
        encoding="utf-8",
    )


def _graph_store(instance_path: Path) -> Memory:
    return GraphStore(instance_path)


def test_recall_finds_nodes_on_one_day(tmp_path: Path) -> None:
    _write_node(
        tmp_path,
        node_id="2026-08-29-fixed-permission-gate",
        node_date="2026-08-29",
        description="Fixed the kinby permission gate",
        subjects="kinby, permission gate",
        body="The gate now checks every tool call.",
    )
    _write_node(
        tmp_path,
        node_id="2026-08-30-planned-memory",
        node_date="2026-08-30",
        description="Planned kinby memory",
        subjects="kinby, memory",
        body="The graph uses markdown nodes.",
    )

    memories = _graph_store(tmp_path).recall(
        "kinby",
        after=date(2026, 8, 30),
        before=date(2026, 8, 30),
    )

    assert memories == (
        MemoryHit(
            node=NodeId("2026-08-30-planned-memory"),
            date=date(2026, 8, 30),
            description="Planned kinby memory",
        ),
    )


def test_recall_returns_the_last_touched_subject_first(tmp_path: Path) -> None:
    _write_node(
        tmp_path,
        node_id="2026-08-20-started-permission-work",
        node_date="2026-08-20",
        description="Started permission work",
        subjects="kinby, permission gate",
        body="The first gate draft used fixed modes.",
    )
    _write_node(
        tmp_path,
        node_id="2026-08-31-finished-permission-work",
        node_date="2026-08-31",
        description="Finished permission work",
        subjects="kinby, permission gate",
        body="The gate now applies rules per tool.",
    )

    memories = _graph_store(tmp_path).recall("permission KINBY")

    assert [memory.node for memory in memories] == [
        NodeId("2026-08-31-finished-permission-work"),
        NodeId("2026-08-20-started-permission-work"),
    ]


def test_episode_is_searchable_and_opens_with_its_trace(tmp_path: Path) -> None:
    node = NodeId("2026-08-30-fixed-deployment")
    _write_node(
        tmp_path,
        node_id=node,
        node_date="2026-08-30",
        description="Fixed the deployment",
        subjects="kinby, deployment",
        tools="grep, bash, edit",
        turn=_TURN_ID,
        body="Found the stale image tag, rebuilt the image, then restarted the container.",
    )
    memory = _graph_store(tmp_path)

    hits = memory.recall("deployment")
    opened = memory.open(node)

    assert [hit.node for hit in hits] == [node]
    assert opened == Episode(
        node=node,
        date=date(2026, 8, 30),
        recaps=RecappedTurn(thread=_THREAD_ID, turn=_TURN_ID),
        description="Fixed the deployment",
        subjects=("kinby", "deployment"),
        tools=("grep", "bash", "edit"),
        body="Found the stale image tag, rebuilt the image, then restarted the container.",
    )


def test_episode_frontmatter_requires_a_turn(tmp_path: Path) -> None:
    node = NodeId("2026-08-30-missing-turn")
    _write_node(
        tmp_path,
        node_id=node,
        node_date="2026-08-30",
        description="Missing the episode turn",
        subjects="kinby, memory",
        tools="bash",
        body="Ran the tests.",
    )

    with pytest.raises(MemoryNodeError, match="invalid frontmatter"):
        _graph_store(tmp_path).open(node)


def test_latest_fact_about_a_subject_wins(tmp_path: Path) -> None:
    _write_node(
        tmp_path,
        node_id="2026-08-10-picked-neo4j",
        node_date="2026-08-10",
        description="Picked Neo4j for memory",
        subjects="memory backend",
        body="The memory backend will use Neo4j.",
    )
    latest = NodeId("2026-08-31-picked-markdown")
    _write_node(
        tmp_path,
        node_id=latest,
        node_date="2026-08-31",
        description="Picked markdown for memory",
        subjects="memory backend",
        body="The memory backend will use markdown.",
    )
    memory = _graph_store(tmp_path)

    current = memory.open(memory.recall("memory backend")[0].node)

    assert isinstance(current, Fact)
    assert current.node == latest
    assert current.body == "The memory backend will use markdown."


def test_recall_returns_no_guess_for_a_non_matching_query(tmp_path: Path) -> None:
    _write_node(
        tmp_path,
        node_id="2026-08-30-planned-memory",
        node_date="2026-08-30",
        description="Planned memory",
        subjects="kinby, memory",
        body="The graph uses markdown nodes.",
    )

    assert _graph_store(tmp_path).recall("gardening") == ()


def test_recall_finds_a_fact_holding_any_word_of_the_query(tmp_path: Path) -> None:
    _write_node(
        tmp_path,
        node_id="2026-08-30-the-ci-flakes-on-the-hub-tests",
        node_date="2026-08-30",
        description="The CI flakes on the hub tests",
        subjects="kinby, ci",
        body="Rerun the job once before looking for a cause.",
    )

    memories = _graph_store(tmp_path).recall("pytest flaky CI")

    assert [memory.node for memory in memories] == [
        NodeId("2026-08-30-the-ci-flakes-on-the-hub-tests")
    ]


def test_recall_ranks_facts_by_words_matched_then_newest(tmp_path: Path) -> None:
    for node_date, description in (
        ("2026-08-20", "The CI flakes on the hub tests"),
        ("2026-08-25", "The CI image pins Python"),
        ("2026-08-31", "The CI runs on Linux"),
    ):
        _write_node(
            tmp_path,
            node_id=f"{node_date}-fact",
            node_date=node_date,
            description=description,
            subjects="kinby",
            body="A lesson.",
        )

    memories = _graph_store(tmp_path).recall("flakes CI ci")

    assert [memory.node for memory in memories] == [
        NodeId("2026-08-20-fact"),
        NodeId("2026-08-31-fact"),
        NodeId("2026-08-25-fact"),
    ]


def test_recall_caps_matching_nodes_at_twenty(tmp_path: Path) -> None:
    for day in range(1, 26):
        _write_node(
            tmp_path,
            node_id=f"2026-08-{day:02d}-memory-note",
            node_date=f"2026-08-{day:02d}",
            description=f"Memory note {day}",
            subjects="kinby, memory",
            body=f"Memory note {day} body.",
        )

    memories = _graph_store(tmp_path).recall("memory")

    assert len(memories) == 20
    assert memories[0].node == NodeId("2026-08-25-memory-note")
    assert memories[-1].node == NodeId("2026-08-06-memory-note")


def test_recall_returns_facts_over_newer_episodes(tmp_path: Path) -> None:
    fact = NodeId("2026-08-20-deploys-use-the-staging-tag")
    _write_node(
        tmp_path,
        node_id=fact,
        node_date="2026-08-20",
        description="Deploys use the staging tag",
        subjects="kinby, deployment",
        body="Tag the image staging before a deploy.",
    )
    _write_node(
        tmp_path,
        node_id="2026-08-31-checked-the-deployment",
        node_date="2026-08-31",
        description="Checked the deployment",
        subjects="kinby, deployment",
        tools="bash",
        turn=_TURN_ID,
        body="Ran the health check.",
    )

    memories = _graph_store(tmp_path).recall("deployment")

    assert [memory.node for memory in memories] == [fact]


def test_recall_finds_a_fact_by_its_source_episodes(tmp_path: Path) -> None:
    """A fact takes its sources' place, so a term only an episode holds still finds it."""
    graph = GraphStore(tmp_path)
    stopped = graph.remember(
        Episode(
            node=NodeId("2026-08-20-stopped-the-two-e2e-test-instances"),
            date=date(2026, 8, 20),
            description="Stopped the two e2e test instances, Pirate and Scratch",
            subjects=("hub",),
            body="Both are stopped.",
            recaps=RecappedTurn(_THREAD_ID, _TURN_ID),
            tools=("instance_lifecycle",),
        )
    )
    inventory = graph.remember(
        Fact(
            node=NodeId("2026-08-31-hub-instance-inventory"),
            date=date(2026, 8, 31),
            description="Hub instance inventory and the state of the test instances",
            subjects=("Pirate", "Scratch"),
            body="Pirate and Scratch are stopped.",
            thread=None,
            sources=(stopped,),
        )
    )
    other = graph.remember(
        Fact(
            node=NodeId("2026-08-31-the-e2e-ping-routine-stalls"),
            date=date(2026, 8, 31),
            description="The e2e-ping routine stalls on approval",
            subjects=("Scratch",),
            body="It waits on an approval.",
            thread=None,
        )
    )

    assert {hit.node for hit in graph.recall("e2e")} == {inventory, other}
    assert [hit.node for hit in graph.recall("e2e test instances")] == [inventory, other]
    assert [hit.node for hit in graph.recall("pirate stopped")] == [inventory]


def _invoice_fact(
    memory: Memory, day: int, description: str, body: str, *sources: NodeId
) -> NodeId:
    return memory.remember(
        Fact(
            node=NodeId(f"2026-10-{day:02d}-fact"),
            date=date(2026, 10, day),
            description=description,
            subjects=("billing",),
            body=body,
            thread=None,
            sources=sources,
        )
    )


def test_recall_finds_a_fact_by_a_word_only_its_body_holds(tmp_path: Path) -> None:
    graph = GraphStore(tmp_path)
    fact = _invoice_fact(graph, 1, "How the user wants invoices", "As PDF, never Word.")

    assert [hit.node for hit in graph.recall("word")] == [fact]


def test_recall_finds_a_fact_by_the_start_of_a_word(tmp_path: Path) -> None:
    graph = GraphStore(tmp_path)
    fact = _invoice_fact(graph, 1, "Invoices go out as PDF", "Never as Word.")

    assert [hit.node for hit in graph.recall("invoic")] == [fact]


def test_recall_finds_a_fact_by_a_subject_only_a_source_episode_holds(tmp_path: Path) -> None:
    graph = GraphStore(tmp_path)
    episode = graph.remember(
        Episode(
            node=NodeId("2026-10-01-sent-the-october-invoice"),
            date=date(2026, 10, 1),
            description="Sent the October invoice",
            subjects=("Acme",),
            body="Sent it as a PDF.",
            recaps=RecappedTurn(_THREAD_ID, _TURN_ID),
            tools=(),
        )
    )
    fact = _invoice_fact(graph, 2, "Invoices go out as PDF", "Never as Word.", episode)

    assert [hit.node for hit in graph.recall("acme")] == [fact]

    graph.forget(episode, _FORGOTTEN_ON)

    assert graph.recall("acme") == ()


def test_recall_ranks_the_fact_bm25_scores_higher_first(tmp_path: Path) -> None:
    graph = GraphStore(tmp_path)
    relevant = _invoice_fact(graph, 1, "Invoices go out as PDF", "Send each invoice as a PDF.")
    passing = _invoice_fact(
        graph,
        2,
        "The weekly status note",
        "List the open work, the blockers and the plan for the week. Mention an invoice only "
        "when the client asks for a PDF copy of it.",
    )

    assert [hit.node for hit in graph.recall("invoice pdf")] == [relevant, passing]


def test_recall_drops_a_fact_forgotten_or_superseded_after_an_earlier_search(
    tmp_path: Path,
) -> None:
    graph = GraphStore(tmp_path)
    older = _deploy_fact(graph, 1)
    forgotten = _deploy_fact(graph, 2)
    assert {hit.node for hit in graph.recall("deploys")} == {older, forgotten}

    newer = _deploy_fact(graph, 3, older)
    graph.forget(forgotten, _FORGOTTEN_ON)

    assert [hit.node for hit in graph.recall("deploys")] == [newer]


def test_recall_follows_node_files_edited_added_and_removed_on_disk(tmp_path: Path) -> None:
    staging = NodeId("2026-08-25-deploys-use-a-tag")
    _write_node(
        tmp_path,
        node_id=staging,
        node_date="2026-08-25",
        description="Deploys use the staging tag",
        subjects="kinby, deployment",
        body="Tag the image before a deploy.",
    )
    graph = GraphStore(tmp_path)
    assert [hit.node for hit in graph.recall("staging")] == [staging]

    _write_node(
        tmp_path,
        node_id=staging,
        node_date="2026-08-25",
        description="Deploys use the production tag",
        subjects="kinby, deployment",
        body="Tag the image before a deploy.",
    )
    assert graph.recall("staging") == ()
    assert [hit.node for hit in graph.recall("production")] == [staging]

    rebuilt = NodeId("2026-08-26-staging-is-rebuilt-nightly")
    _write_node(
        tmp_path,
        node_id=rebuilt,
        node_date="2026-08-26",
        description="Staging is rebuilt nightly",
        subjects="kinby",
        body="Expect it down at midnight.",
    )
    assert [hit.node for hit in graph.recall("staging")] == [rebuilt]

    (tmp_path / "memory" / "graph" / f"{rebuilt}.md").unlink()
    assert graph.recall("staging") == ()


@pytest.mark.parametrize("query", ["Straße", "straße", "STRASSE", "Hauptstraße"])
def test_recall_folds_case_in_the_query_and_the_nodes_alike(tmp_path: Path, query: str) -> None:
    graph = GraphStore(tmp_path)
    fact = _invoice_fact(graph, 1, "Lives on Hauptstraße 5", "Ship to the Straße address.")

    assert [hit.node for hit in graph.recall(query)] == [fact]


@pytest.mark.parametrize(
    ("query", "found"),
    [
        ("invoic \x00", True),
        ("inv\x00oic", True),
        ("\x00", False),
        ("invoic \ud800", True),
        ("\ud800", False),
    ],
)
def test_recall_ignores_a_nul_and_a_lone_surrogate_in_the_query(
    tmp_path: Path, query: str, found: bool
) -> None:
    graph = GraphStore(tmp_path)
    fact = _invoice_fact(graph, 1, "Invoices go out as PDF", "Never as Word.")

    assert [hit.node for hit in graph.recall(query)] == ([fact] if found else [])


def test_recall_rebuilds_a_deleted_or_unreadable_search_index(tmp_path: Path) -> None:
    graph = GraphStore(tmp_path)
    lessons = _install_lessons(graph)
    expected = graph.recall("install")
    state = tmp_path / ".state"

    for path in state.iterdir():
        path.unlink()
    rebuilt = graph.recall("install")
    for path in state.iterdir():
        path.write_bytes(b"not a search index")
    rebuilt_again = graph.recall("install")

    assert len(expected) == len(lessons)
    assert rebuilt == expected
    assert rebuilt_again == expected


@pytest.mark.parametrize(
    ("written", "damaged"),
    [
        pytest.param(b"workbench TEXT", b"workbencx TEXT", id="a column is missing"),
        pytest.param(b"Install lesson 1", b"\xffnstall lesson 1", id="text is not UTF-8"),
        pytest.param(
            b"2026-09-01Install lesson 1", b"20x6-09-01Install lesson 1", id="a date is no date"
        ),
    ],
)
def test_recall_rebuilds_an_index_sqlite_opens_but_search_cannot_read(
    tmp_path: Path, written: bytes, damaged: bytes
) -> None:
    graph = GraphStore(tmp_path)
    _install_lessons(graph)
    expected = graph.recall("install")
    (index,) = (tmp_path / ".state").iterdir()
    content = index.read_bytes()
    assert written in content

    index.write_bytes(content.replace(written, damaged))

    assert graph.recall("install") == expected


def test_recall_leaves_an_index_another_connection_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = GraphStore(tmp_path)
    _install_lessons(graph)
    expected = graph.recall("install")
    (index,) = (tmp_path / ".state").iterdir()
    monkeypatch.setattr(sqlite3, "connect", partial(sqlite3.connect, timeout=0))

    with closing(sqlite3.connect(index, isolation_level=None)) as other:
        other.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            graph.recall("install")

    assert graph.recall("install") == expected


def test_recall_returns_episodes_when_no_fact_matches(tmp_path: Path) -> None:
    _write_node(
        tmp_path,
        node_id="2026-08-20-planned-memory",
        node_date="2026-08-20",
        description="Planned kinby memory",
        subjects="kinby, memory",
        body="The graph uses markdown nodes.",
    )
    for day in (25, 31):
        _write_node(
            tmp_path,
            node_id=f"2026-08-{day}-checked-the-deployment",
            node_date=f"2026-08-{day}",
            description="Checked the deployment",
            subjects="kinby, deployment",
            tools="bash",
            turn=_TURN_ID,
            body="Ran the health check.",
        )

    memories = _graph_store(tmp_path).recall("deployment")

    assert [memory.node for memory in memories] == [
        NodeId("2026-08-31-checked-the-deployment"),
        NodeId("2026-08-25-checked-the-deployment"),
    ]


def test_recall_returns_facts_and_episodes_within_a_date_bound(tmp_path: Path) -> None:
    _write_node(
        tmp_path,
        node_id="2026-08-25-deploys-use-the-staging-tag",
        node_date="2026-08-25",
        description="Deploys use the staging tag",
        subjects="kinby, deployment",
        body="Tag the image staging before a deploy.",
    )
    _write_node(
        tmp_path,
        node_id="2026-08-26-checked-the-deployment",
        node_date="2026-08-26",
        description="Checked the deployment",
        subjects="kinby, deployment",
        tools="bash",
        turn=_TURN_ID,
        body="Ran the health check.",
    )
    _write_node(
        tmp_path,
        node_id="2026-08-31-rolled-back-the-deployment",
        node_date="2026-08-31",
        description="Rolled back the deployment",
        subjects="kinby, deployment",
        tools="bash",
        turn=_TURN_ID,
        body="Restored the previous image.",
    )

    memories = _graph_store(tmp_path).recall("deployment", after=date(2026, 8, 25))
    before_the_rollback = _graph_store(tmp_path).recall("deployment", before=date(2026, 8, 30))

    assert {memory.node for memory in memories} == {
        NodeId("2026-08-31-rolled-back-the-deployment"),
        NodeId("2026-08-26-checked-the-deployment"),
        NodeId("2026-08-25-deploys-use-the-staging-tag"),
    }
    assert {memory.node for memory in before_the_rollback} == {
        NodeId("2026-08-26-checked-the-deployment"),
        NodeId("2026-08-25-deploys-use-the-staging-tag"),
    }


def test_recall_caps_matching_episodes_at_twenty(tmp_path: Path) -> None:
    for day in range(1, 26):
        _write_node(
            tmp_path,
            node_id=f"2026-08-{day:02d}-checked-memory",
            node_date=f"2026-08-{day:02d}",
            description=f"Checked memory {day}",
            subjects="kinby, memory",
            tools="bash",
            turn=_TURN_ID,
            body=f"Checked memory {day}.",
        )

    memories = _graph_store(tmp_path).recall("memory")

    assert len(memories) == 20
    assert memories[0].node == NodeId("2026-08-25-checked-memory")
    assert memories[-1].node == NodeId("2026-08-06-checked-memory")


def test_recall_caps_facts_and_episodes_within_a_date_bound_at_twenty(tmp_path: Path) -> None:
    for day in range(1, 26):
        episode = day % 2 == 0
        _write_node(
            tmp_path,
            node_id=f"2026-08-{day:02d}-memory-{day}",
            node_date=f"2026-08-{day:02d}",
            description=f"Memory {day}",
            subjects="kinby, memory",
            tools="bash" if episode else None,
            turn=_TURN_ID if episode else None,
            body=f"Memory {day}.",
        )

    memories = _graph_store(tmp_path).recall("memory", after=date(2026, 8, 1))

    assert len(memories) == 20
    assert memories[0].node == NodeId("2026-08-25-memory-25")
    assert memories[1].node == NodeId("2026-08-24-memory-24")
    assert memories[-1].node == NodeId("2026-08-06-memory-6")


def test_recall_falls_back_to_episodes_past_a_forgotten_fact(tmp_path: Path) -> None:
    forgotten_fact = NodeId("2026-08-31-deploys-use-the-staging-tag")
    _write_node(
        tmp_path,
        node_id=forgotten_fact,
        node_date="2026-08-31",
        description="Deploys use the staging tag",
        subjects="kinby, deployment",
        body="Tag the image staging before a deploy.",
    )
    forgotten_episode = NodeId("2026-08-26-rolled-back-the-deployment")
    episode = NodeId("2026-08-25-checked-the-deployment")
    for node, node_date in ((forgotten_episode, "2026-08-26"), (episode, "2026-08-25")):
        _write_node(
            tmp_path,
            node_id=node,
            node_date=node_date,
            description="Worked on the deployment",
            subjects="kinby, deployment",
            tools="bash",
            turn=_TURN_ID,
            body="Ran the health check.",
        )
    memory = _graph_store(tmp_path)

    memory.forget(forgotten_fact, _FORGOTTEN_ON)
    memory.forget(forgotten_episode, _FORGOTTEN_ON)

    assert [hit.node for hit in memory.recall("deployment")] == [episode]
    assert [hit.node for hit in memory.recall("deployment", after=date(2026, 8, 1))] == [episode]


def test_remember_writes_a_fact_that_later_recall_finds(tmp_path: Path) -> None:
    node = NodeId("2026-09-01-picked-markdown")
    fact = Fact(
        node=node,
        date=date(2026, 9, 1),
        thread=_THREAD_ID,
        description="Picked markdown for memory",
        subjects=("memory backend", "kinby"),
        body="The memory backend uses markdown until evals justify a database.",
    )
    memory = _graph_store(tmp_path)

    remembered = memory.remember(fact)

    assert remembered == node
    assert memory.recall("memory backend") == (
        MemoryHit(
            node=node,
            date=date(2026, 9, 1),
            description="Picked markdown for memory",
        ),
    )
    assert memory.open(node) == fact
    assert (tmp_path / "memory" / "graph" / f"{node}.md").read_text(encoding="utf-8") == (
        "---\n"
        "date: 2026-09-01\n"
        f"thread: {_THREAD_ID}\n"
        'description: "Picked markdown for memory"\n'
        'subjects: ["memory backend", "kinby"]\n'
        "---\n"
        "The memory backend uses markdown until evals justify a database.\n"
    )
    assert every_event(EventLog(tmp_path / ".state")) == []


def test_remember_writes_a_fact_with_its_source_episodes(tmp_path: Path) -> None:
    node = NodeId("2026-09-03-deploys-on-friday")
    fact = Fact(
        node=node,
        date=date(2026, 9, 3),
        thread=_THREAD_ID,
        description="Deploys on Friday",
        subjects=("deployment",),
        body="Every deploy so far went out on a Friday.",
        sources=(NodeId("2026-08-29-deployed-kinby"), NodeId("2026-09-01-deployed-kinby")),
    )
    memory = _graph_store(tmp_path)

    memory.remember(fact)

    assert memory.open(node) == fact
    assert (tmp_path / "memory" / "graph" / f"{node}.md").read_text(encoding="utf-8") == (
        "---\n"
        "date: 2026-09-03\n"
        f"thread: {_THREAD_ID}\n"
        'description: "Deploys on Friday"\n'
        'subjects: ["deployment"]\n'
        'sources: ["2026-08-29-deployed-kinby", "2026-09-01-deployed-kinby"]\n'
        "---\n"
        "Every deploy so far went out on a Friday.\n"
    )


def _deploy_fact(memory: Memory, day: int, *supersedes: NodeId) -> NodeId:
    return memory.remember(
        Fact(
            node=NodeId(f"2026-09-0{day}-deploy-day"),
            date=date(2026, 9, day),
            description=f"Deploys go out on day {day}",
            subjects=("deployment",),
            body="Deploy then.",
            thread=_THREAD_ID,
            supersedes=supersedes,
        )
    )


def test_remember_writes_a_fact_with_the_facts_it_supersedes(tmp_path: Path) -> None:
    memory = _graph_store(tmp_path)
    older = _deploy_fact(memory, 1)

    newer = _deploy_fact(memory, 2, older)

    opened = memory.open(newer)
    assert isinstance(opened, Fact)
    assert opened.supersedes == (older,)
    assert f'supersedes: ["{older}"]\n' in (
        tmp_path / "memory" / "graph" / f"{newer}.md"
    ).read_text(encoding="utf-8")


def test_a_superseded_fact_is_hidden_and_its_file_left_as_it_was(tmp_path: Path) -> None:
    graph = GraphStore(tmp_path)
    older = _deploy_fact(graph, 1)
    older_path = tmp_path / "memory" / "graph" / f"{older}.md"
    document = older_path.read_text(encoding="utf-8")

    newer = _deploy_fact(graph, 2, older)

    assert older_path.read_text(encoding="utf-8") == document
    assert [hit.node for hit in graph.recall("deploys")] == [newer]
    assert [node.node for node in graph.nodes()] == [newer]
    assert [fact.node for fact in graph.live_facts()] == [newer]
    assert graph.forgotten_facts() == []
    with pytest.raises(NodeNotFound, match="was superseded"):
        graph.open(older)


def test_forgetting_a_replacement_leaves_the_facts_it_superseded_hidden(tmp_path: Path) -> None:
    graph = GraphStore(tmp_path)
    older = _deploy_fact(graph, 1)
    newer = _deploy_fact(graph, 2, older)

    graph.forget(newer, _FORGOTTEN_ON)

    assert graph.recall("deploys") == ()
    assert graph.live_facts() == []
    with pytest.raises(NodeNotFound, match="was superseded"):
        graph.open(older)


def test_remember_writes_a_run_episode_and_a_fact_marked_with_their_workbench(
    tmp_path: Path,
) -> None:
    run_id = UUID("33333333-3333-3333-3333-333333333333")
    episode = Episode(
        node=NodeId("2026-09-02-fixed-the-pnpm-install"),
        date=date(2026, 9, 2),
        description="Fixed the pnpm install",
        subjects=("pnpm",),
        body="The lockfile was stale.",
        recaps=RecappedRun(run=run_id, generation=1),
        tools=(),
        workbench="landing",
    )
    fact = Fact(
        node=NodeId("2026-09-03-pnpm-needs-a-fresh-lockfile"),
        date=date(2026, 9, 3),
        description="pnpm needs a fresh lockfile",
        subjects=("pnpm",),
        body="Run pnpm install before the checks.",
        thread=_THREAD_ID,
        sources=(episode.node,),
        workbench="landing",
    )
    memory = _graph_store(tmp_path)

    memory.remember(episode)
    memory.remember(fact)

    assert memory.open(episode.node) == episode
    assert memory.open(fact.node) == fact
    assert (tmp_path / "memory" / "graph" / f"{episode.node}.md").read_text(encoding="utf-8") == (
        "---\n"
        "date: 2026-09-02\n"
        f"run: {run_id}\n"
        "generation: 1\n"
        'workbench: "landing"\n'
        'description: "Fixed the pnpm install"\n'
        'subjects: ["pnpm"]\n'
        "tools: []\n"
        "---\n"
        "The lockfile was stale.\n"
    )
    assert 'workbench: "landing"\n' in (
        tmp_path / "memory" / "graph" / f"{fact.node}.md"
    ).read_text(encoding="utf-8")


def _install_lessons(memory: Memory) -> dict[str | None, NodeId]:
    """One install lesson marked with each of two workbenches, and one unmarked."""
    return {
        workbench: memory.remember(
            Fact(
                node=NodeId(f"2026-09-0{day}-install-lesson"),
                date=date(2026, 9, day),
                description=f"Install lesson {day}",
                subjects=("install",),
                body="Install before the checks.",
                thread=None,
                workbench=workbench,
            )
        )
        for day, workbench in ((1, "landing"), (2, "cec-backend"), (3, None))
    }


def test_recall_for_a_run_returns_its_workbench_memory_and_the_unmarked(tmp_path: Path) -> None:
    memory = _graph_store(tmp_path)
    lessons = _install_lessons(memory)

    memories = memory.recall("install", workbench="landing")

    assert [hit.node for hit in memories] == [lessons[None], lessons["landing"]]


def test_recall_in_the_owner_turn_returns_memory_with_any_mark(tmp_path: Path) -> None:
    memory = _graph_store(tmp_path)
    lessons = _install_lessons(memory)

    memories = memory.recall("install")

    assert [hit.node for hit in memories] == [
        lessons[None],
        lessons["cec-backend"],
        lessons["landing"],
    ]


def test_the_memory_marked_with_a_workbench_moves_to_another_graph_forgotten_facts_too(
    tmp_path: Path,
) -> None:
    source, target = GraphStore(tmp_path / "home"), GraphStore(tmp_path / "teammate")
    lessons = _install_lessons(source)
    forgotten = source.remember(
        Fact(
            node=NodeId("2026-09-04-pnpm-lesson"),
            date=date(2026, 9, 4),
            description="Use pnpm",
            subjects=("pnpm",),
            body="Install with pnpm.",
            thread=None,
            workbench="landing",
        )
    )
    source.forget(forgotten, _FORGOTTEN_ON)

    documents = source.marked("landing")
    written = target.take(documents)
    for node in documents:
        source.prune(node)

    assert sorted(written) == sorted([lessons["landing"], forgotten])
    assert [hit.node for hit in target.recall("install")] == [lessons["landing"]]
    assert [gone.fact.node for gone in target.forgotten_facts()] == [forgotten]
    assert [hit.node for hit in source.recall("install")] == [
        lessons[None],
        lessons["cec-backend"],
    ]
    assert source.forgotten_facts() == []


def test_a_graph_takes_no_node_it_holds_already(tmp_path: Path) -> None:
    source, target = GraphStore(tmp_path / "home"), GraphStore(tmp_path / "teammate")
    node = _install_lessons(source)["landing"]
    target.take(source.marked("landing"))
    target.forget(node, _FORGOTTEN_ON)

    written = target.take(source.marked("landing"))

    assert written == {}
    assert target.recall("install") == ()


def test_a_forgotten_node_a_graph_takes_hides_the_live_copy_it_held_until_restored(
    tmp_path: Path,
) -> None:
    source, target = GraphStore(tmp_path / "home"), GraphStore(tmp_path / "teammate")
    node = _install_lessons(source)["landing"]
    target.take(source.marked("landing"))
    held = target.marked("landing")
    source.forget(node, _FORGOTTEN_ON)

    replaced = target.take(source.marked("landing"))
    forgotten = [gone.fact.node for gone in target.forgotten_facts()]
    target.restore(replaced)

    assert replaced == held
    assert forgotten == [node]
    assert [hit.node for hit in target.recall("install")] == [node]


def test_remember_escapes_frontmatter_values(tmp_path: Path) -> None:
    node = NodeId("2026-09-01-frontmatter-shaped-fact")
    fact = Fact(
        node=node,
        date=date(2026, 9, 1),
        thread=_THREAD_ID,
        description="A delimiter follows\n---\ntombstone: true",
        subjects=("memory, graph", "subject]\n---\ntombstone: true"),
        body="The frontmatter-shaped text is data.",
    )
    memory = _graph_store(tmp_path)

    memory.remember(fact)

    node_path = tmp_path / "memory" / "graph" / f"{node}.md"
    document = node_path.read_text(encoding="utf-8")
    assert document.splitlines().count("---") == 2
    assert memory.open(node) == fact
    assert memory.recall("memory graph")[0].node == node


def test_forget_tombstones_a_fact_and_excludes_it_from_recall_and_open(
    tmp_path: Path,
) -> None:
    node = NodeId("2026-09-01-picked-markdown")
    _write_node(
        tmp_path,
        node_id=node,
        node_date="2026-09-01",
        description="Picked markdown for memory",
        subjects="memory backend, kinby",
        body="The memory backend uses markdown until evals justify a database.",
    )
    node_path = tmp_path / "memory" / "graph" / f"{node}.md"
    memory = _graph_store(tmp_path)

    memory.forget(node, _FORGOTTEN_ON)

    assert node_path.is_file()
    assert "tombstone: true\n" in node_path.read_text(encoding="utf-8")
    assert memory.recall("memory backend") == ()
    with pytest.raises(NodeNotFound, match="was forgotten"):
        memory.open(node)
    assert every_event(EventLog(tmp_path / ".state")) == []


def test_a_fact_without_a_thread_added_by_the_user_is_recalled_and_opened(tmp_path: Path) -> None:
    node = NodeId("2026-09-02-likes-coffee")
    graph_path = tmp_path / "memory" / "graph"
    graph_path.mkdir(parents=True)
    (graph_path / f"{node}.md").write_text(
        (
            "---\n"
            "date: 2026-09-02\n"
            "description: Likes coffee\n"
            "subjects: [coffee]\n"
            "source: user\n"
            "---\n"
            "Black, no sugar.\n"
        ),
        encoding="utf-8",
    )
    memory = _graph_store(tmp_path)

    assert [hit.node for hit in memory.recall("coffee")] == [node]
    assert memory.open(node) == Fact(
        node=node,
        date=date(2026, 9, 2),
        description="Likes coffee",
        subjects=("coffee",),
        body="Black, no sugar.",
        thread=None,
        added_by_user=True,
    )


def test_remember_writes_a_user_fact_with_its_source_and_no_thread(tmp_path: Path) -> None:
    node = NodeId("2026-09-02-likes-coffee")
    fact = Fact(
        node=node,
        date=date(2026, 9, 2),
        description="Likes coffee",
        subjects=("coffee",),
        body="Black, no sugar.",
        thread=None,
        added_by_user=True,
    )
    memory = _graph_store(tmp_path)

    memory.remember(fact)

    assert memory.open(node) == fact
    assert (tmp_path / "memory" / "graph" / f"{node}.md").read_text(encoding="utf-8") == (
        "---\n"
        "date: 2026-09-02\n"
        'description: "Likes coffee"\n'
        'subjects: ["coffee"]\n'
        "source: user\n"
        "---\n"
        "Black, no sugar.\n"
    )


def test_episode_frontmatter_requires_a_thread(tmp_path: Path) -> None:
    node = NodeId("2026-08-30-missing-thread")
    graph_path = tmp_path / "memory" / "graph"
    graph_path.mkdir(parents=True)
    (graph_path / f"{node}.md").write_text(
        (
            "---\n"
            "date: 2026-08-30\n"
            f"turn: {_TURN_ID}\n"
            "description: Missing the episode thread\n"
            "subjects: [kinby]\n"
            "tools: [bash]\n"
            "---\n"
            "Ran the tests.\n"
        ),
        encoding="utf-8",
    )

    with pytest.raises(MemoryNodeError, match="invalid frontmatter"):
        _graph_store(tmp_path).open(node)


def test_open_refuses_an_id_that_was_never_written(tmp_path: Path) -> None:
    with pytest.raises(NodeNotFound, match="was not found"):
        _graph_store(tmp_path).open(NodeId("2026-09-01-never-written"))


def test_a_broken_node_is_skipped_with_a_warning_and_still_refuses_to_open(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _write_node(
        tmp_path,
        node_id="2026-09-01-picked-markdown",
        node_date="2026-09-01",
        description="Picked markdown for memory",
        subjects="memory backend, kinby",
        body="The memory backend uses markdown until evals justify a database.",
    )
    broken = NodeId("2026-09-02-truncated")
    broken_path = tmp_path / "memory" / "graph" / f"{broken}.md"
    broken_path.write_text("---\ndate: 2026-09-02\ndescrip", encoding="utf-8")
    memory = GraphStore(tmp_path)

    with caplog.at_level(logging.WARNING, logger="kinby.memory.graph"):
        nodes = memory.nodes()
    [nodes_warning] = caplog.records
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="kinby.memory.graph"):
        hits = memory.recall("memory")
    [recall_warning] = caplog.records

    assert [node.node for node in nodes] == [NodeId("2026-09-01-picked-markdown")]
    assert [hit.node for hit in hits] == [NodeId("2026-09-01-picked-markdown")]
    assert str(broken_path) in nodes_warning.getMessage()
    assert str(broken_path) in recall_warning.getMessage()
    with pytest.raises(MemoryNodeError, match="invalid frontmatter"):
        memory.open(broken)
    with pytest.raises(MemoryNodeError, match="invalid frontmatter"):
        memory.forget(broken, _FORGOTTEN_ON)


def test_remember_and_forget_leave_no_staging_file(tmp_path: Path) -> None:
    node = NodeId("2026-09-01-picked-markdown")
    memory = _graph_store(tmp_path)
    graph_path = tmp_path / "memory" / "graph"

    memory.remember(
        Fact(
            node=node,
            date=date(2026, 9, 1),
            thread=_THREAD_ID,
            description="Picked markdown for memory",
            subjects=("memory backend",),
            body="The memory backend uses markdown.",
        )
    )
    after_remember = sorted(path.name for path in graph_path.iterdir())
    memory.forget(node, _FORGOTTEN_ON)

    assert after_remember == [f"{node}.md"]
    assert sorted(path.name for path in graph_path.iterdir()) == [f"{node}.md"]


def test_a_node_with_invalid_utf8_is_skipped_and_refuses_to_open(tmp_path: Path) -> None:
    _write_node(
        tmp_path,
        node_id="2026-09-01-picked-markdown",
        node_date="2026-09-01",
        description="Picked markdown for memory",
        subjects="memory backend, kinby",
        body="The memory backend uses markdown until evals justify a database.",
    )
    broken = NodeId("2026-09-02-cut-mid-character")
    (tmp_path / "memory" / "graph" / f"{broken}.md").write_bytes(
        b"---\ndate: 2026-09-02\ndescription: Caf" + "é".encode()[:1]
    )
    memory = GraphStore(tmp_path)

    assert [node.node for node in memory.nodes()] == [NodeId("2026-09-01-picked-markdown")]
    with pytest.raises(MemoryNodeError, match="invalid frontmatter"):
        memory.open(broken)


def test_a_failed_remember_keeps_the_node_and_leaves_no_staging_file(tmp_path: Path) -> None:
    node = NodeId("2026-09-01-picked-markdown")
    fact = Fact(
        node=node,
        date=date(2026, 9, 1),
        thread=_THREAD_ID,
        description="Picked markdown for memory",
        subjects=("memory backend",),
        body="The memory backend uses markdown.",
    )
    memory = _graph_store(tmp_path)
    memory.remember(fact)
    node_path = tmp_path / "memory" / "graph" / f"{node}.md"
    before = node_path.read_bytes()

    with pytest.raises(UnicodeEncodeError):
        memory.remember(
            Fact(
                node=node,
                date=date(2026, 9, 1),
                thread=_THREAD_ID,
                description="Picked markdown for memory",
                subjects=("memory backend",),
                body="A lone surrogate \ud800 cannot be written.",
            )
        )

    assert [path.name for path in node_path.parent.iterdir()] == [f"{node}.md"]
    assert node_path.read_bytes() == before
