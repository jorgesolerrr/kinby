"""Rank the knowledge graph's nodes for recall with SQLite FTS5 (ADR 0137)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from kinby.contracts import NodeId
from kinby.memory.facade import Fact, MemoryHit, MemoryNode

# A row of node_text has the rowid of its node's row in nodes, and holds its text casefolded, as the
# query is, since unicode61 only lowercases: "Straße" folds to "strasse" on both sides. A fact's
# episodes column holds the description and subjects of its live source episodes, since a fact
# takes their place in recall (ADR 0100).
_SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    id INTEGER PRIMARY KEY,
    node TEXT NOT NULL UNIQUE,
    modified INTEGER NOT NULL,
    size INTEGER NOT NULL,
    fact INTEGER NOT NULL,
    date TEXT NOT NULL,
    description TEXT NOT NULL,
    workbench TEXT,
    forgotten INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS cites (fact TEXT NOT NULL, episode TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS supersedes (fact TEXT NOT NULL, node TEXT NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS node_text USING fts5(description, subjects, body, episodes);
"""

_LIVE_NODES = """
SELECT nodes.node, nodes.date, nodes.description, nodes.fact
FROM node_text JOIN nodes ON nodes.id = node_text.rowid
WHERE NOT nodes.forgotten
AND nodes.node NOT IN (SELECT node FROM supersedes)
AND (:after IS NULL OR nodes.date >= :after)
AND (:before IS NULL OR nodes.date <= :before)
AND (:workbench IS NULL OR nodes.workbench IS NULL OR nodes.workbench = :workbench)
"""

_EPISODE_WORDS = """
SELECT fact.id, group_concat(source.description || ' ' || source.subjects, ' ')
FROM cites
JOIN nodes AS fact ON fact.node = cites.fact
LEFT JOIN nodes AS episode ON episode.node = cites.episode AND NOT episode.forgotten
LEFT JOIN node_text AS source ON source.rowid = episode.id
GROUP BY fact.id
"""

type _Stamp = tuple[int, int]


@dataclass(frozen=True)
class NodeFile:
    """The node one file holds, forgotten or live."""

    memory: MemoryNode
    forgotten: bool


@dataclass(frozen=True)
class Match:
    """A live node a search found."""

    hit: MemoryHit
    fact: bool


class SearchIndex:
    """The graph's node files indexed in one SQLite file, which the files can always rebuild.

    Before each search the index reads again the files that changed, were added or were removed
    since it last saw them. A missing or unreadable index file is rebuilt from the files.
    """

    def __init__(self, path: Path, graph: Path, read: Callable[[Path], NodeFile | None]) -> None:
        self._path = path
        self._graph = graph
        self._read = read

    def search(
        self,
        query: str,
        *,
        after: date | None,
        before: date | None,
        workbench: str | None,
    ) -> list[Match]:
        """Each live node within inclusive date bounds holding any word of *query* or a word it
        begins, the best BM25 match first, then the newest. A query with no words matches every
        node. With *workbench*, only the nodes marked with it and the unmarked match."""
        terms = _terms(query)
        if query.split() and not terms:
            return []
        try:
            return self._search(terms, after=after, before=before, workbench=workbench)
        except (sqlite3.DatabaseError, UnicodeDecodeError) as exc:
            if _in_use(exc):
                raise
        # No term makes SQLite raise, so what failed is the index file.
        self._path.unlink(missing_ok=True)
        Path(f"{self._path}-journal").unlink(missing_ok=True)
        return self._search(terms, after=after, before=before, workbench=workbench)

    def _search(
        self,
        terms: list[str],
        *,
        after: date | None,
        before: date | None,
        workbench: str | None,
    ) -> list[Match]:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self._path, isolation_level=None)) as db:
            db.executescript(_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            self._reindex(db)
            db.execute("COMMIT")
            rows = db.execute(
                f"{_LIVE_NODES} AND node_text MATCH :match "
                "ORDER BY bm25(node_text), nodes.date DESC, nodes.node DESC"
                if terms
                else f"{_LIVE_NODES} ORDER BY nodes.date DESC, nodes.node DESC",
                {
                    "after": None if after is None else after.isoformat(),
                    "before": None if before is None else before.isoformat(),
                    "workbench": workbench,
                    "match": " OR ".join(_prefix(term) for term in terms),
                },
            )
            return [
                Match(MemoryHit(NodeId(node), _date(day), description), bool(fact))
                for node, day, description, fact in rows
            ]

    def _reindex(self, db: sqlite3.Connection) -> None:
        on_disk: dict[NodeId, _Stamp] = {}
        if self._graph.is_dir():
            for path in self._graph.glob("*.md"):
                stat = path.stat()
                on_disk[NodeId(path.stem)] = (stat.st_mtime_ns, stat.st_size)
        indexed: dict[NodeId, _Stamp] = {
            node: (modified, size)
            for node, modified, size in db.execute("SELECT node, modified, size FROM nodes")
        }
        stale = [node for node, stamp in indexed.items() if on_disk.get(node) != stamp]
        fresh = [node for node, stamp in on_disk.items() if indexed.get(node) != stamp]
        if not stale and not fresh:
            return
        for node in stale:
            _drop(db, node)
        for node in fresh:
            file = self._read(self._graph / f"{node}.md")
            if file is not None:
                _add(db, file, on_disk[node])
        db.executemany(
            "UPDATE node_text SET episodes = ? WHERE rowid = ?",
            [(words or "", fact) for fact, words in db.execute(_EPISODE_WORDS).fetchall()],
        )


def _drop(db: sqlite3.Connection, node: NodeId) -> None:
    db.execute("DELETE FROM node_text WHERE rowid = (SELECT id FROM nodes WHERE node = ?)", (node,))
    db.execute("DELETE FROM nodes WHERE node = ?", (node,))
    db.execute("DELETE FROM cites WHERE fact = ?", (node,))
    db.execute("DELETE FROM supersedes WHERE fact = ?", (node,))


def _add(db: sqlite3.Connection, file: NodeFile, stamp: _Stamp) -> None:
    memory = file.memory
    fact = isinstance(memory, Fact)
    row = db.execute(
        "INSERT INTO nodes (node, modified, size, fact, date, description, workbench, forgotten) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            memory.node,
            *stamp,
            fact,
            memory.date.isoformat(),
            memory.description,
            memory.workbench,
            file.forgotten,
        ),
    ).lastrowid
    db.execute(
        "INSERT INTO node_text (rowid, description, subjects, body, episodes) "
        "VALUES (?, ?, ?, ?, '')",
        (
            row,
            memory.description.casefold(),
            " ".join(memory.subjects).casefold(),
            memory.body.casefold(),
        ),
    )
    if isinstance(memory, Fact):
        db.executemany(
            "INSERT INTO cites VALUES (?, ?)", [(memory.node, node) for node in memory.sources]
        )
        db.executemany(
            "INSERT INTO supersedes VALUES (?, ?)",
            [(memory.node, node) for node in memory.supersedes],
        )


def _terms(query: str) -> list[str]:
    """The distinct words of *query*, casefolded, without what FTS5 and UTF-8 cannot hold: a NUL
    and a lone surrogate."""
    words = (
        word.casefold().replace("\0", "").encode(errors="ignore").decode() for word in query.split()
    )
    return sorted(set(words) - {""})


def _prefix(term: str) -> str:
    """An FTS5 query for the words *term*, one of `_terms`, begins, its quotes escaped so it is
    never syntax."""
    escaped = term.replace('"', '""')
    return f'"{escaped}"*'


def _date(day: str) -> date:
    """The date a row holds. One that is no date is the index's error, as a damaged page is."""
    try:
        return date.fromisoformat(day)
    except (TypeError, ValueError) as exc:
        raise sqlite3.DataError(f"The memory search index holds the date {day!r}.") from exc


def _in_use(error: sqlite3.DatabaseError | UnicodeDecodeError) -> bool:
    """Whether *error* means another connection holds the index, which says nothing about the
    file."""
    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
    return code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
