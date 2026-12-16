"""Bring an SQLite database to the newest revision of its Alembic history (ADR 0140).

One upgrade runs in one ``BEGIN IMMEDIATE`` transaction, which also makes a second upgrade of the
same database wait and then find it current.
"""

import logging
import sqlite3
from collections.abc import Collection, Mapping
from contextlib import closing
from pathlib import Path
from typing import cast

from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.runtime.migration import MigrationContext, MigrationInfo, MigrationStep, RevisionStep
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, create_engine
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

#: How long an upgrade waits for another one of the same database to finish.
_WAIT_SECONDS = 600
_VERSION_TABLE = "alembic_version"
# Alembic would log "non-transactional DDL" on each open, though the runner holds one transaction.
logging.getLogger("alembic").setLevel(logging.WARNING)

type Layout = dict[str, list[tuple[object, ...]]]


class DatabaseUpgradeError(Exception):
    """The database was left as it was: unknown to kinby, not backed up, or a revision failed."""


def backup_path(database: Path) -> Path:
    """Where the copy taken before the latest upgrade of *database* lives."""
    return database.with_name(f"{database.stem}.pre-upgrade{database.suffix}")


def upgrade_database(database: Path, revisions: Path) -> None:
    """Apply every revision in *revisions* that *database* lacks, all or none.

    An empty database runs the whole history. One without a revision is adopted when each of its
    tables matches the base revision's, and then runs the whole history too, so the base revision
    makes only what is missing. An existing database is backed up first.
    """
    script = ScriptDirectory(str(revisions), version_locations=[str(revisions)])
    engine = create_engine(
        URL.create("sqlite", database=str(database)),
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
        connect_args={"timeout": _WAIT_SECONDS},
    )
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                _upgrade(connection, database, script)
            except BaseException:
                # SQLite ends the transaction itself on some errors, such as a full disk.
                if cast(sqlite3.Connection, connection.connection.driver_connection).in_transaction:
                    connection.exec_driver_sql("ROLLBACK")
                raise
            connection.exec_driver_sql("COMMIT")
    finally:
        engine.dispose()


def _upgrade(connection: Connection, database: Path, script: ScriptDirectory) -> None:
    current = MigrationContext.configure(connection).get_current_heads()
    head = script.get_current_head()
    if current == (head,):
        return
    if not current:
        layout = _layout(connection)
        if layout:
            _check_unversioned(layout, database, script)
            _back_up(database)
    else:
        _check_known(current, database, script)
        _back_up(database)
    _apply(connection, database, script)


def _check_known(current: tuple[str, ...], database: Path, script: ScriptDirectory) -> None:
    known = {revision.revision for revision in script.walk_revisions()}
    if len(current) != 1 or current[0] not in known:
        raise DatabaseUpgradeError(
            f"{database.name} is at revision {', '.join(current)}, which this kinby does not "
            "know. A newer kinby may have upgraded it: run that one, or restore a backup."
        )


def _check_unversioned(layout: Layout, database: Path, script: ScriptDirectory) -> None:
    base = _base_layout(script)
    for table, columns in layout.items():
        if base.get(table) != columns:
            raise DatabaseUpgradeError(
                f"{database.name} has no revision and its table {table} is not one kinby "
                "made, so it was left untouched."
            )


def _base_layout(script: ScriptDirectory) -> Layout:
    """The tables a fresh install of the base revision makes."""
    engine = create_engine("sqlite://", isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as connection:
            _apply(connection, Path(":memory:"), script, target=_base(script))
            return _layout(connection)
    finally:
        engine.dispose()


def _base(script: ScriptDirectory) -> str:
    base = script.get_base()
    assert base is not None, "a revision history has one base"
    return base


def _layout(connection: Connection) -> Layout:
    tables = connection.exec_driver_sql(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
        f"AND name != '{_VERSION_TABLE}' ORDER BY name"
    ).scalars()
    return {
        table: [
            tuple(column)
            for column in connection.exec_driver_sql(
                "SELECT * FROM pragma_table_info(?)", (table,)
            ).all()
        ]
        for table in tables
    }


def _back_up(database: Path) -> None:
    """Copy *database* before the upgrade writes. The last copy stays until this one is whole.

    The copy reads through its own connection: SQLite refuses to back up from a connection in a
    write transaction. The upgrade's transaction keeps any other writer out until it commits.
    """
    backup = backup_path(database)
    partial = backup.with_name(f"{backup.name}.partial")
    try:
        partial.unlink(missing_ok=True)
        with (
            closing(sqlite3.connect(database)) as source,
            closing(sqlite3.connect(partial)) as target,
        ):
            source.backup(target)
        partial.replace(backup)
    except (sqlite3.Error, OSError) as exc:
        raise DatabaseUpgradeError(
            f"{database.name} was not upgraded: backing it up to {backup.name} failed: {exc}"
        ) from exc


def _apply(
    connection: Connection, database: Path, script: ScriptDirectory, target: str = "heads"
) -> None:
    pending: list[RevisionStep] = []
    applied: list[MigrationInfo] = []

    def steps(heads: tuple[str, ...], _: MigrationContext) -> list[RevisionStep]:
        revisions = script.iterate_revisions(target, heads, implicit_base=True)
        pending[:] = [
            MigrationStep.upgrade_from_script(script.revision_map, revision)
            for revision in reversed(list(revisions))
        ]
        return pending

    def record(
        ctx: MigrationContext, step: MigrationInfo, heads: Collection[str], run_args: Mapping
    ) -> None:
        applied.append(step)

    with EnvironmentContext(Config(), script, fn=steps) as environment:
        environment.configure(connection=connection, on_version_apply=record)
        try:
            environment.run_migrations()
        except Exception as exc:
            step = (
                f"revision {pending[len(applied)].revision.revision}"
                if len(applied) < len(pending)
                else "its revision table"
            )
            # The hub shows the last line of the instance's output, so the cause fits on one.
            cause = " ".join(str(exc.orig if isinstance(exc, DBAPIError) else exc).split())
            raise DatabaseUpgradeError(
                f"{database.name} was not upgraded: {step} failed: {cause}. It keeps the "
                "schema, rows and revision it had."
            ) from exc
