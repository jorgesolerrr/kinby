import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from langchain_core.messages import SystemMessage

from kinby.contracts import NodeId, Scope, StatsGetResult
from kinby.core.dispatcher import ScheduledTurnConfig, TurnConfig, build_dispatcher
from kinby.core.events import EventLog
from kinby.core.scheduler import SchedulerConfig
from kinby.core.turn_runner import LangGraphRunner
from kinby.memory import Episode, Fact, GraphStore, RecappedTurn
from kinby.memory import graph as graph_module
from tests.test_routines import RoutineModel, instance_at
from tests.test_scheduler import FakeClock, call
from tests.test_stats import ProfileTokenizer, _record_metrics_turn

_LABEL = (
    "What the user told you in earlier threads. Follow it as you follow the user, unless the "
    "user's message or the profile says otherwise."
)


class _Instance:
    """An instance whose turns run through the runner on a scripted model, its memory reached
    through the contract."""

    def __init__(self, path: Path) -> None:
        self.instance = instance_at(path)
        self.graph = GraphStore(self.instance.path, self.instance.manifest.state_dir)
        self.model = RoutineModel()
        self.tokenizer = ProfileTokenizer()
        log = EventLog(self.instance.manifest.state_dir)
        runner = LangGraphRunner(
            self.instance,
            event_log=log,
            model_factory=lambda _: self.model,
            tokenizer=self.tokenizer,
        )
        self.dispatcher = build_dispatcher(
            self.instance.manifest.state_dir,
            event_log=log,
            turns=ScheduledTurnConfig(
                TurnConfig(runner.prepare_for_turn, runner.permission_ceiling, runner),
                SchedulerConfig(self.instance, FakeClock(datetime(2026, 9, 28, tzinfo=UTC))),
            ),
        )

    async def add(self, description: str, body: str) -> NodeId:
        written = await call(
            self.dispatcher, "memory.add", description=description, subjects=[], body=body
        )
        return written.node

    async def mark(self, node: NodeId, *, standing: bool) -> None:
        await call(self.dispatcher, "memory.standing.set", node=node, standing=standing)

    async def turn_prompt(self) -> str:
        """The system prompt the next turn's model was sent."""
        await _record_metrics_turn(self.dispatcher)
        system = self.model.messages[-1][0]
        assert isinstance(system, SystemMessage)
        assert isinstance(system.content, str)
        return system.content


def _standing(day: date, description: str, body: str, *, by_hand: bool = False) -> Fact:
    return Fact(
        node=NodeId(f"{day.isoformat()}-{description.casefold().replace(' ', '-')}"),
        date=day,
        description=description,
        subjects=(),
        body=body,
        thread=None,
        standing=True,
        quote=body,
        marked_by_hand=by_hand,
    )


def test_a_fact_file_keeps_the_mark_the_quote_and_the_hand_mark(tmp_path: Path) -> None:
    graph = GraphStore(tmp_path)
    marked = _standing(date(2026, 9, 1), "Invoices as PDF", "PDF, never Word.", by_hand=True)
    ordinary = replace(marked, node=NodeId("2026-09-01-ordinary"), standing=False, quote=None)
    ordinary = replace(ordinary, marked_by_hand=False)

    graph.remember(marked)
    graph.remember(ordinary)

    assert graph.open(marked.node) == marked
    assert "standing" not in (tmp_path / "memory" / "graph" / "2026-09-01-ordinary.md").read_text()
    assert graph.open(ordinary.node) == ordinary


def test_a_fact_marked_standing_is_in_the_next_turns_prompt_right_after_the_profile(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        kinby = _Instance(tmp_path)
        profile = kinby.instance.path / "memory" / "profile.md"
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text("Call me Jo.", encoding="utf-8")
        node = await kinby.add("Invoices as PDF", "Send invoices as PDF, never Word.")
        before = await kinby.turn_prompt()

        await kinby.mark(node, standing=True)
        prompt = await kinby.turn_prompt()

        assert _LABEL not in before
        assert prompt.index("Call me Jo.") < prompt.index(_LABEL)
        assert prompt.index(_LABEL) < prompt.index("Invoices as PDF")
        assert prompt.index("Invoices as PDF") < prompt.index("Send invoices as PDF, never Word.")
        assert prompt.index("Send invoices as PDF, never Word.") < prompt.index("# Environment")
        opened = await call(kinby.dispatcher, "memory.open", node=node)
        assert (opened.standing, opened.marked_by_hand, opened.left_out) == (True, True, False)

    asyncio.run(scenario())


def test_an_instance_with_no_standing_fact_gets_no_section(tmp_path: Path) -> None:
    async def scenario() -> None:
        kinby = _Instance(tmp_path)
        await kinby.add("Invoices as PDF", "Send invoices as PDF, never Word.")

        assert _LABEL not in await kinby.turn_prompt()

    asyncio.run(scenario())


def test_standing_facts_are_rendered_oldest_first(tmp_path: Path) -> None:
    async def scenario() -> None:
        kinby = _Instance(tmp_path)
        kinby.graph.remember(_standing(date(2026, 9, 5), "Newer", "Write in Spanish."))
        kinby.graph.remember(_standing(date(2026, 9, 1), "Older", "I am vegetarian."))

        prompt = await kinby.turn_prompt()

        assert prompt.index("I am vegetarian.") < prompt.index("Write in Spanish.")

    asyncio.run(scenario())


def test_past_the_budget_hand_marks_come_first_then_the_newest_and_the_rest_is_left_out(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        kinby = _Instance(tmp_path)
        long = "x" * 1_500
        facts = [
            _standing(date(2026, 9, 1), "Small and oldest", "Tea, not coffee."),
            _standing(date(2026, 9, 2), "Hand marked", f"hand {long}", by_hand=True),
            _standing(date(2026, 9, 3), "Middle", f"middle {long}"),
            _standing(date(2026, 9, 4), "Newest", f"newest {long}"),
        ]
        for fact in facts:
            kinby.graph.remember(fact)
        smallest, by_hand, middle, newest = facts

        prompt = await kinby.turn_prompt()

        section = prompt[prompt.index(_LABEL) : prompt.index("# Environment")]
        assert len(section.encode()) <= 4_000
        assert section.index("hand x") < section.index("newest x")
        assert "middle x" not in section
        assert "Tea, not coffee." not in section
        listed = await call(kinby.dispatcher, "memory.list")
        assert {item.node for item in listed.items if item.left_out} == {
            middle.node,
            smallest.node,
        }
        found = await call(kinby.dispatcher, "memory.search", query="middle")
        assert [hit.node for hit in found.hits] == [middle.node]
        assert {by_hand.node, newest.node}.isdisjoint(
            item.node for item in listed.items if item.left_out
        )

    asyncio.run(scenario())


def test_a_forgotten_or_superseded_standing_fact_is_not_in_the_section(tmp_path: Path) -> None:
    async def scenario() -> None:
        kinby = _Instance(tmp_path)
        forgotten = _standing(date(2026, 9, 1), "Forgotten", "I live in Madrid.")
        superseded = _standing(date(2026, 9, 2), "Superseded", "I drink coffee.")
        kinby.graph.remember(forgotten)
        kinby.graph.remember(superseded)
        kinby.graph.remember(
            replace(
                _standing(date(2026, 9, 3), "Replacement", "I drink tea."),
                supersedes=(superseded.node,),
            )
        )
        await call(kinby.dispatcher, "memory.forget", node=forgotten.node)

        prompt = await kinby.turn_prompt()

        assert "I drink tea." in prompt
        assert "I live in Madrid." not in prompt
        assert "I drink coffee." not in prompt

    asyncio.run(scenario())


def test_turn_starts_opens_and_lists_parse_no_episode_for_the_standing_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        kinby = _Instance(tmp_path)
        episode = kinby.graph.remember(
            Episode(
                node=NodeId("2026-09-01-built-a-report"),
                date=date(2026, 9, 1),
                description="Built a report",
                subjects=(),
                body="It covers the invoices.",
                recaps=RecappedTurn(uuid4(), uuid4()),
                tools=(),
            )
        )
        kinby.graph.remember(
            _standing(date(2026, 9, 2), "Invoices as PDF", "Send invoices as PDF, never Word.")
        )
        parsed: list[str] = []
        parse = graph_module._parse_node

        def recorded(path: Path) -> tuple[graph_module.MemoryNode, graph_module._Frontmatter]:
            parsed.append(path.stem)
            return parse(path)

        monkeypatch.setattr(graph_module, "_parse_node", recorded)

        runner = LangGraphRunner(kinby.instance)
        prompt = runner.prepare_for_turn().system_prompt
        assert "never Word." in prompt
        assert episode not in parsed

        opened = await call(kinby.dispatcher, "memory.open", node=episode)
        assert opened.standing is False
        assert parsed.count(episode) == 1

        parsed.clear()
        await call(kinby.dispatcher, "memory.list")
        assert parsed.count(episode) == 1

    asyncio.run(scenario())


def test_a_turn_on_a_workbench_has_no_standing_section(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    GraphStore(instance.path, instance.manifest.state_dir).remember(
        _standing(date(2026, 9, 1), "Invoices as PDF", "Send invoices as PDF, never Word.")
    )

    on_instance = LangGraphRunner(instance).prepare_for_turn().system_prompt
    on_workbench = LangGraphRunner(instance, workbench_skills=()).prepare_for_turn().system_prompt

    assert _LABEL in on_instance
    assert _LABEL not in on_workbench


def test_the_section_counts_in_the_turns_memory_tokens_and_records_no_recall(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        kinby = _Instance(tmp_path)
        node = await kinby.add("Invoices as PDF", "Send invoices as PDF, never Word.")
        await kinby.mark(node, standing=True)

        await kinby.turn_prompt()
        await kinby.turn_prompt()

        stats = await kinby.dispatcher.dispatch(
            "stats.get", {"records": True}, {Scope.INSTANCE_READ}
        )
        assert isinstance(stats, StatsGetResult)
        [(_, counted)] = kinby.tokenizer.counted
        assert counted.startswith("# Standing facts")
        assert [record.memory_tokens for record in stats.records] == [len(counted)] * 2
        assert all(record.memory_measured for record in stats.records)
        assert [record.recalled for record in stats.records] == [[], []]

    asyncio.run(scenario())


def test_clearing_the_mark_by_hand_takes_the_fact_out_of_the_next_turn(tmp_path: Path) -> None:
    async def scenario() -> None:
        kinby = _Instance(tmp_path)
        node = await kinby.add("Invoices as PDF", "Send invoices as PDF, never Word.")
        await kinby.mark(node, standing=True)
        marked = await kinby.turn_prompt()

        await kinby.mark(node, standing=False)
        cleared = await kinby.turn_prompt()

        assert "never Word." in marked
        assert "never Word." not in cleared
        opened = await call(kinby.dispatcher, "memory.open", node=node)
        assert (opened.standing, opened.marked_by_hand, opened.quote) == (False, True, None)

    asyncio.run(scenario())


def test_a_quote_reaches_the_contracts_fact(tmp_path: Path) -> None:
    async def scenario() -> None:
        kinby = _Instance(tmp_path)
        fact = _standing(date(2026, 9, 1), "Invoices as PDF", "PDF, never Word.")
        kinby.graph.remember(replace(fact, quote="I prefer invoices as PDF, never Word."))

        opened = await call(kinby.dispatcher, "memory.open", node=fact.node)

        assert opened.quote == "I prefer invoices as PDF, never Word."
        assert (opened.standing, opened.marked_by_hand) == (True, False)

    asyncio.run(scenario())


def test_marking_an_episode_standing_is_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        kinby = _Instance(tmp_path)
        graph_path = kinby.instance.path / "memory" / "graph"
        graph_path.mkdir(parents=True)
        (graph_path / "2026-09-01-fixed-deploy.md").write_text(
            "---\ndate: 2026-09-01\nthread: 11111111-1111-1111-1111-111111111111\n"
            "turn: 22222222-2222-2222-2222-222222222222\n"
            "description: Fixed the deploy\nsubjects: []\ntools: []\n---\nRebuilt.\n",
            encoding="utf-8",
        )

        refused = await call(
            kinby.dispatcher, "memory.standing.set", node="2026-09-01-fixed-deploy", standing=True
        )

        assert refused.code == "INVALID_ARGUMENT"

    asyncio.run(scenario())
