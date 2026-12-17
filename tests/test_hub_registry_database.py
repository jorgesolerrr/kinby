"""The hub registry upgrades on open: from layouts kinby shipped before Alembic and from each
shipped revision, populated, to what a fresh registry holds, keeping every row in order."""

import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from kinby.database_upgrade import DatabaseUpgradeError, backup_path
from kinby.hub.registry import REVISIONS, HubRegistry

_FIXTURES = Path(__file__).with_name("hub_registries")
#: A shipped revision never changes: a registry that ran it would not run it again.
_FROZEN = {
    "0001_baseline.py": "11ca61d8ee61f1338888a0dafaec47601ee35075f7a95b346d3a5a1d78fbd415",
}
#: The table each column that names a row of another table points at.
_REFERENCES = {
    "instance_id": "instances",
    "workbench_id": "instances",
    "owner_id": "instances",
    "operation_id": "operations",
    "run_id": "factory_runs",
    "channel_id": "channels",
    "notification_id": "notifications",
    "line_id": "lines",
}
_DESCRIPTION = '{"setup_fields": []}'
#: Values the upgrade reads.
_SPECIAL = {
    ("package_descriptions", "selection"): ("null", '{"id":"writer"}'),
    ("package_descriptions", "description"): (_DESCRIPTION, _DESCRIPTION),
}

type Rows = dict[str, list[tuple[object, ...]]]


def _value(table: str, column: str, kind: str, row: int) -> object:
    """Row 0 sorts after row 1, so a copy that loses the insertion order shows."""
    if (table, column) in _SPECIAL:
        return _SPECIAL[table, column][row]
    if column == "id" or column in _REFERENCES:
        return f"{_REFERENCES.get(column, table)}-{'ba'[row]}"
    if kind == "INTEGER":
        return row
    if kind == "REAL":
        return row + 0.5
    return f"{column}-{'ba'[row]}"


def _columns(db: sqlite3.Connection, table: str) -> list[tuple[str, str]]:
    return [(row[1], row[2]) for row in db.execute(f"PRAGMA table_info('{table}')")]


def _tables(db: sqlite3.Connection) -> list[str]:
    return [
        name
        for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name != 'alembic_version' "
            "ORDER BY rowid"
        )
    ]


def _populated(directory: Path, fixture: Path) -> None:
    """Two rows in each table of *fixture*, which reference each other."""
    directory.mkdir()
    with closing(sqlite3.connect(directory / "registry.sqlite")) as db, db:
        db.executescript(fixture.read_text(encoding="utf-8"))
        for table in _tables(db):
            columns = _columns(db, table)
            names = ", ".join(name for name, _ in columns)
            marks = ", ".join("?" * len(columns))
            db.executemany(
                f"INSERT INTO {table} ({names}) VALUES ({marks})",
                [
                    tuple(_value(table, name, kind, row) for name, kind in columns)
                    for row in range(2)
                ],
            )


def _rows(database: Path, columns: dict[str, list[str]]) -> Rows:
    with closing(sqlite3.connect(database)) as db:
        return {
            table: db.execute(f"SELECT {', '.join(names)} FROM {table} ORDER BY rowid").fetchall()
            for table, names in columns.items()
        }


def _kept(directory: Path, fresh: Path) -> dict[str, list[str]]:
    """The columns of *directory*'s tables that a fresh registry has too."""
    with (
        closing(sqlite3.connect(directory / "registry.sqlite")) as db,
        closing(sqlite3.connect(fresh / "registry.sqlite")) as fresh_db,
    ):
        current = {
            table: {name for name, _ in _columns(fresh_db, table)} for table in _tables(fresh_db)
        }
        return {
            table: [name for name, _ in _columns(db, table) if name in current[table]]
            for table in _tables(db)
            if table in current
        }


def _schema(directory: Path) -> list[object]:
    """Each table's columns and foreign keys, each index, and the revision. The columns an upgrade
    adds come last in a table, so their order is not compared."""
    with closing(sqlite3.connect(directory / "registry.sqlite")) as db:
        tables = [
            (
                table,
                sorted(tuple(row[1:]) for row in db.execute(f"PRAGMA table_info('{table}')")),
                sorted(tuple(row[2:]) for row in db.execute(f"PRAGMA foreign_key_list('{table}')")),
            )
            for table in _tables(db)
        ]
        indexes = [
            (name, table, " ".join(sql.split()))
            for name, table, sql in db.execute(
                "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'index' "
                "AND sql IS NOT NULL ORDER BY name"
            )
        ]
        revision = db.execute("SELECT version_num FROM alembic_version").fetchall()
        return [sorted(tables), indexes, revision]


@pytest.mark.parametrize("fixture", sorted(_FIXTURES.glob("*.sql")), ids=lambda path: path.stem)
def test_a_shipped_registry_upgrades_to_a_fresh_one_and_keeps_its_rows_in_order(
    tmp_path: Path, fixture: Path
) -> None:
    fresh = tmp_path / "fresh"
    HubRegistry(fresh).close()
    shipped = tmp_path / "shipped"
    _populated(shipped, fixture)
    database = shipped / "registry.sqlite"
    kept = _kept(shipped, fresh)
    before = _rows(database, kept)

    HubRegistry(shipped).close()

    assert _schema(shipped) == _schema(fresh)
    assert _rows(database, kept) == before
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    if fixture.stem.startswith("unversioned"):
        assert _rows(backup_path(database), kept) == before


def test_a_registry_a_newer_kinby_upgraded_is_refused_before_anything_is_written(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "hub"
    HubRegistry(directory).close()
    with closing(sqlite3.connect(directory / "registry.sqlite")) as db, db:
        db.execute("UPDATE alembic_version SET version_num = '9999'")
    before = (directory / "registry.sqlite").read_bytes()

    with pytest.raises(DatabaseUpgradeError, match=r"registry\.sqlite is at revision 9999"):
        HubRegistry(directory)

    assert (directory / "registry.sqlite").read_bytes() == before
    assert not (directory / "registry.pre-upgrade.sqlite").exists()


def test_a_registry_table_missing_a_column_no_upgrade_adds_is_refused_before_anything_is_written(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "hub"
    directory.mkdir()
    with closing(sqlite3.connect(directory / "registry.sqlite")) as db, db:
        db.execute("CREATE TABLE hub_metadata (key TEXT PRIMARY KEY)")
    before = (directory / "registry.sqlite").read_bytes()

    with pytest.raises(DatabaseUpgradeError, match="its table hub_metadata is not one kinby made"):
        HubRegistry(directory)

    assert (directory / "registry.sqlite").read_bytes() == before
    assert not (directory / "registry.pre-upgrade.sqlite").exists()


def test_a_registry_whose_upgrade_would_fail_after_a_table_copy_is_left_untouched(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "hub"
    _populated(directory, _FIXTURES / "unversioned-236.sql")
    with closing(sqlite3.connect(directory / "registry.sqlite")) as db, db:
        # A notifications table from a kinby that shipped for one day, which no upgrade knows.
        db.execute(
            "CREATE TABLE notifications (id TEXT PRIMARY KEY, instance_id TEXT NOT NULL, "
            "source_key TEXT NOT NULL, header TEXT NOT NULL, title TEXT NOT NULL, "
            "text TEXT NOT NULL, link TEXT, options TEXT NOT NULL, raised_at TEXT NOT NULL)"
        )
        before = db.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()
        rows = db.execute("SELECT * FROM operations ORDER BY rowid").fetchall()

    with pytest.raises(DatabaseUpgradeError, match="revision 0001 failed: 'thread_id'"):
        HubRegistry(directory)

    with closing(sqlite3.connect(directory / "registry.sqlite")) as db:
        assert db.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall() == (
            before
        )
        assert db.execute("SELECT * FROM operations ORDER BY rowid").fetchall() == rows
    assert not (directory / "registry.pre-upgrade.sqlite").exists()


def test_every_shipped_revision_is_frozen_and_has_a_fixture() -> None:
    revisions = sorted(REVISIONS.glob("*.py"))

    assert {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in revisions} == (
        _FROZEN
    )
    assert {path.name.partition("_")[0] for path in revisions} <= {
        path.stem for path in _FIXTURES.glob("*.sql")
    }
