"""The instance database upgrades on open: from each layout kinby shipped before Alembic and from
each shipped revision, populated, to what a fresh install makes, keeping every row in order."""

import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from kinby.instance.database import DATABASE_NAME, REVISIONS, open_database

_FIXTURES = Path(__file__).with_name("instance_databases")
#: A shipped revision never changes: a database that ran it would not run it again.
_FROZEN = {
    "0001_baseline.py": "b2c62b970d24238fbe3aaaff33a699782e81133ec953498ecb84d65a1715d05f",
}
_ROWS: dict[str, list[tuple[object, ...]]] = {
    "events": [
        ("thread-b", 1, "turn-1", "turn.started", "2026-01-01T00:00:00Z", "{}"),
        ("thread-a", 1, "turn-2", "turn.started", "2026-01-01T00:00:01Z", "{}"),
        (
            "thread-a",
            2,
            "turn-2",
            "signal.received",
            "2026-01-01T00:00:02Z",
            '{"delivery": {"delivery_id": "d-1"}}',
        ),
        ("thread-b", 2, "turn-1", "turn.completed", "2026-01-01T00:00:03Z", "{}"),
    ],
    "heads": [
        ("thread-b", 2, "2026-01-01T00:00:03Z"),
        ("thread-a", 2, "2026-01-01T00:00:02Z"),
    ],
    "threads": [
        ("thread-b", "Second", "2026-01-01T00:00:00Z", 0),
        ("thread-a", None, "2026-01-01T00:00:01Z", 1),
    ],
    "waiting_deliveries": [("turn-3", '{"text": "hello"}')],
    "reminders": [
        (
            "reminder-1",
            "Water the plants",
            None,
            "thread-a",
            "2026-02-01T09:00:00Z",
            "Europe/Madrid",
            "2026-01-01T00:00:00Z",
            "pending",
            None,
            None,
            None,
            None,
        ),
    ],
    "config_changes": [("kinby.yaml", "{}"), ("SOUL.md", "{}")],
    "recalls": [("run-2", "{}"), ("run-1", "{}")],
}


def _populated(state_dir: Path, fixture: Path) -> dict[str, list[tuple[object, ...]]]:
    state_dir.mkdir()
    with closing(sqlite3.connect(state_dir / DATABASE_NAME)) as db, db:
        db.executescript(fixture.read_text(encoding="utf-8"))
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master")}
        for table, rows in _ROWS.items():
            if table in tables:
                marks = ", ".join("?" * len(rows[0]))
                db.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)
    return _rows(state_dir, set(_ROWS) & tables)


def _rows(state_dir: Path, tables: set[str]) -> dict[str, list[tuple[object, ...]]]:
    with closing(sqlite3.connect(state_dir / DATABASE_NAME)) as db:
        return {
            table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in tables
        }


def _schema(state_dir: Path) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(state_dir / DATABASE_NAME)) as db:
        objects = db.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY name")
        revision = db.execute("SELECT version_num FROM alembic_version").fetchall()
        return [
            (kind, name, table, " ".join((sql or "").split())) for kind, name, table, sql in objects
        ] + revision


@pytest.mark.parametrize("fixture", sorted(_FIXTURES.glob("*.sql")), ids=lambda path: path.stem)
def test_a_shipped_database_upgrades_to_a_fresh_install_and_keeps_its_rows_in_order(
    tmp_path: Path, fixture: Path
) -> None:
    fresh = tmp_path / "fresh"
    open_database(fresh).close()
    shipped = tmp_path / "shipped"
    before = _populated(shipped, fixture)

    open_database(shipped).close()

    assert _schema(shipped) == _schema(fresh)
    assert _rows(shipped, set(before)) == before


def test_every_shipped_revision_is_frozen_and_has_a_fixture() -> None:
    revisions = sorted(REVISIONS.glob("*.py"))

    assert {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in revisions} == (
        _FROZEN
    )
    assert {path.name.partition("_")[0] for path in revisions} <= {
        path.stem for path in _FIXTURES.glob("*.sql")
    }
