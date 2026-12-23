"""The Alembic runner on real SQLite files, with the revision chains in tests/revisions: 0001
makes a table, or also upgrades an older layout of it, 0002 rebuilds it with a new column, and
0003 adds another or fails."""

import re
import shutil
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest

from kinby.database_upgrade import DatabaseUpgradeError, backup_path, upgrade_database

_REVISIONS = Path(__file__).with_name("revisions")


def _chain(tmp_path: Path, *names: str) -> Path:
    chain = tmp_path / "revisions"
    chain.mkdir()
    for name in names:
        shutil.copy(_REVISIONS / name, chain)
    return chain


def _at_0001(path: Path) -> Path:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
        db.executemany("INSERT INTO notes (body) VALUES (?)", [("first",), ("second",)])
        db.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        db.execute("INSERT INTO alembic_version VALUES ('0001')")
    return path


def _state(path: Path) -> tuple[list[tuple[object, ...]], ...]:
    with closing(sqlite3.connect(path)) as db:
        return (
            db.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall(),
            db.execute("SELECT * FROM notes ORDER BY rowid").fetchall(),
            db.execute("SELECT version_num FROM alembic_version").fetchall(),
        )


@pytest.fixture
def upgrades(tmp_path: Path) -> Path:
    return _chain(tmp_path, "0001_notes.py", "0002_tag_notes.py")


def test_a_revision_failing_after_a_table_rebuild_leaves_schema_rows_and_revision(
    tmp_path: Path,
) -> None:
    revisions = _chain(tmp_path, "0001_notes.py", "0002_tag_notes.py", "0003_fails.py")
    database = _at_0001(tmp_path / "db.sqlite")
    before = _state(database)

    with pytest.raises(DatabaseUpgradeError, match="revision 0003 failed: the disk is gone"):
        upgrade_database(database, revisions)

    assert _state(database) == before


def test_an_upgrade_applies_every_pending_revision_and_keeps_a_backup(
    tmp_path: Path, upgrades: Path
) -> None:
    database = _at_0001(tmp_path / "db.sqlite")
    before = _state(database)

    upgrade_database(database, upgrades)

    assert _state(database)[1:] == (
        [(1, "first", "kept"), (2, "second", "kept")],
        [("0002",)],
    )
    assert _state(backup_path(database)) == before


def test_a_database_several_revisions_behind_runs_each_in_order_and_keeps_one_backup(
    tmp_path: Path,
) -> None:
    revisions = _chain(tmp_path, "0001_notes.py", "0002_tag_notes.py", "0003_pin_notes.py")
    database = _at_0001(tmp_path / "db.sqlite")
    before = _state(database)

    upgrade_database(database, revisions)

    assert _state(database)[1:] == (
        [(1, "first", "kept", 0), (2, "second", "kept", 0)],
        [("0003",)],
    )
    assert ("index", "notes_by_tag") in [row[:2] for row in _state(database)[0]]
    assert _state(backup_path(database)) == before
    assert sorted(path.name for path in tmp_path.glob("db*")) == [
        "db.pre-upgrade.sqlite",
        "db.sqlite",
    ]


def test_an_empty_database_runs_the_whole_history_and_needs_no_backup(
    tmp_path: Path, upgrades: Path
) -> None:
    database = tmp_path / "db.sqlite"

    upgrade_database(database, upgrades)

    assert _state(database)[1:] == ([], [("0002",)])
    assert not backup_path(database).exists()


def test_reopening_a_current_database_changes_neither_it_nor_its_backup(
    tmp_path: Path, upgrades: Path
) -> None:
    database = _at_0001(tmp_path / "db.sqlite")
    upgrade_database(database, upgrades)
    upgraded = database.read_bytes()
    backup = backup_path(database).read_bytes()

    upgrade_database(database, upgrades)
    upgrade_database(database, upgrades)

    assert database.read_bytes() == upgraded
    assert backup_path(database).read_bytes() == backup


@pytest.mark.parametrize("revision", ["0009", "not-a-revision", "head", "000", "0001+1"])
def test_a_revision_this_kinby_does_not_know_is_refused_before_anything_is_written(
    tmp_path: Path, upgrades: Path, revision: str
) -> None:
    database = _at_0001(tmp_path / "db.sqlite")
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE alembic_version SET version_num = ?", (revision,))
    before = database.read_bytes()

    with pytest.raises(
        DatabaseUpgradeError, match=f"revision {re.escape(revision)}, which this kinby"
    ):
        upgrade_database(database, upgrades)

    assert database.read_bytes() == before
    assert not backup_path(database).exists()


def test_an_unversioned_table_kinby_did_not_make_is_refused_before_anything_is_written(
    tmp_path: Path, upgrades: Path
) -> None:
    database = tmp_path / "db.sqlite"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, text TEXT)")
    before = database.read_bytes()

    with pytest.raises(DatabaseUpgradeError, match="table notes is not one kinby made"):
        upgrade_database(database, upgrades)

    assert database.read_bytes() == before
    assert not backup_path(database).exists()


def test_an_unversioned_table_whose_name_holds_a_quote_is_refused(
    tmp_path: Path, upgrades: Path
) -> None:
    database = tmp_path / "db.sqlite"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("""CREATE TABLE "user's" (id INTEGER PRIMARY KEY)""")

    with pytest.raises(DatabaseUpgradeError, match="table user's is not one kinby made"):
        upgrade_database(database, upgrades)


def test_an_unversioned_layout_the_base_revision_made_is_adopted(
    tmp_path: Path, upgrades: Path
) -> None:
    database = _at_0001(tmp_path / "db.sqlite")
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("DROP TABLE alembic_version")

    upgrade_database(database, upgrades)

    assert _state(database)[1:] == (
        [(1, "first", "kept"), (2, "second", "kept")],
        [("0002",)],
    )


def _with_older_tables(path: Path, column: str) -> Path:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            f"CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL, {column} TEXT)"
        )
        db.execute("INSERT INTO notes (body) VALUES ('first')")
        db.execute("CREATE TABLE drafts (id INTEGER PRIMARY KEY, body TEXT)")
    return path


def test_an_unversioned_layout_with_columns_the_base_revision_upgrades_is_adopted(
    tmp_path: Path,
) -> None:
    revisions = _chain(tmp_path, "0001_notes_from_drafts.py", "0002_tag_notes.py")
    database = _with_older_tables(tmp_path / "db.sqlite", "title")

    upgrade_database(database, revisions)

    assert _state(database)[1:] == ([(1, "first", "kept")], [("0002",)])


def test_an_unversioned_column_the_base_revision_does_not_drop_is_refused(
    tmp_path: Path,
) -> None:
    revisions = _chain(tmp_path, "0001_notes_from_drafts.py", "0002_tag_notes.py")
    database = _with_older_tables(tmp_path / "db.sqlite", "author")
    before = database.read_bytes()

    with pytest.raises(DatabaseUpgradeError, match="table notes is not one kinby made"):
        upgrade_database(database, revisions)

    assert database.read_bytes() == before


def test_an_unversioned_table_missing_a_column_the_base_revision_does_not_add_is_refused(
    tmp_path: Path,
) -> None:
    revisions = _chain(tmp_path, "0001_notes_from_drafts.py", "0002_tag_notes.py")
    database = tmp_path / "db.sqlite"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
    backup_path(database).write_bytes(b"the previous backup")
    before = database.read_bytes()

    with pytest.raises(DatabaseUpgradeError, match="table notes is not one kinby made"):
        upgrade_database(database, revisions)

    assert database.read_bytes() == before
    assert backup_path(database).read_bytes() == b"the previous backup"


def test_a_failed_backup_stops_the_upgrade_and_keeps_the_previous_backup(
    tmp_path: Path, upgrades: Path
) -> None:
    database = _at_0001(tmp_path / "db.sqlite")
    before = _state(database)
    backup_path(database).write_bytes(b"the previous backup")
    blocker = backup_path(database).with_name(f"{backup_path(database).name}.partial")
    blocker.mkdir()

    with pytest.raises(DatabaseUpgradeError, match="backing it up"):
        upgrade_database(database, upgrades)

    assert _state(database) == before
    assert backup_path(database).read_bytes() == b"the previous backup"

    blocker.rmdir()
    upgrade_database(database, upgrades)

    assert _state(backup_path(database)) == before


def test_a_partial_backup_an_earlier_upgrade_left_is_written_over(
    tmp_path: Path, upgrades: Path
) -> None:
    database = _at_0001(tmp_path / "db.sqlite")
    before = _state(database)
    backup_path(database).with_name(f"{backup_path(database).name}.partial").write_bytes(b"torn")

    upgrade_database(database, upgrades)

    assert _state(backup_path(database)) == before


def test_a_revision_sqlite_rolls_back_itself_fails_with_its_revision_and_cause(
    tmp_path: Path,
) -> None:
    revisions = _chain(tmp_path, "0001_notes.py", "0002_tag_notes.py", "0003_conflicts.py")
    database = _at_0001(tmp_path / "db.sqlite")
    before = _state(database)

    with pytest.raises(DatabaseUpgradeError) as refused:
        upgrade_database(database, revisions)

    assert str(refused.value) == (
        "db.sqlite was not upgraded: revision 0003 failed: UNIQUE constraint failed: notes.id. "
        "It keeps the schema, rows and revision it had."
    )
    assert _state(database) == before


def test_a_version_table_that_cannot_be_made_fails_the_upgrade_with_the_cause(
    tmp_path: Path, upgrades: Path
) -> None:
    database = tmp_path / "db.sqlite"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
        db.execute("CREATE INDEX alembic_version ON notes (body)")

    with pytest.raises(
        DatabaseUpgradeError, match="there is already an index named alembic_version"
    ):
        upgrade_database(database, upgrades)


def test_databases_upgraded_at_once_upgrade_once_and_back_up_the_original(
    tmp_path: Path, upgrades: Path
) -> None:
    database = _at_0001(tmp_path / "db.sqlite")
    before = _state(database)
    start = threading.Barrier(4)
    failures: list[BaseException] = []

    def upgrade() -> None:
        start.wait()
        try:
            upgrade_database(database, upgrades)
        except BaseException as exc:
            failures.append(exc)

    threads = [threading.Thread(target=upgrade) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert failures == []
    assert _state(database)[1:] == (
        [(1, "first", "kept"), (2, "second", "kept")],
        [("0002",)],
    )
    assert _state(backup_path(database)) == before
