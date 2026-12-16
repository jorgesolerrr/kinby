"""The instance database: one SQLite file in the state directory that holds the instance's events,
thread records, waiting deliveries, reminders, config changes and coding-session recalls (ADR 0116,
ADR 0136)."""

import sqlite3
import threading
from pathlib import Path

from kinby.database_upgrade import upgrade_database

DATABASE_NAME = "instance.sqlite"
#: The instance database's revision history.
REVISIONS = Path(__file__).with_name("revisions")
_connecting = threading.Lock()
_upgraded: set[Path] = set()
#: A delivery's provider id, which its arrival event carries.
DELIVERY_ID = "json_extract(payload, '$.delivery.delivery_id')"


def open_database(state_dir: Path) -> sqlite3.Connection:
    """Connect to the instance database in *state_dir*, making or upgrading it when needed.

    Each statement commits on its own, and a write of several opens its transaction with
    ``BEGIN IMMEDIATE``. Any thread may use the connection, one thread at a time.
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    return connect(state_dir / DATABASE_NAME)


def connect(path: Path) -> sqlite3.Connection:
    """Connect to the instance database at *path*, upgrading it on its first open in this process.

    Raises ``DatabaseUpgradeError`` when the database cannot be brought to the newest revision.
    """
    # Two connections that switch a new database to WAL at once may fail without waiting.
    with _connecting:
        if path not in _upgraded:
            upgrade_database(path, REVISIONS)
            _upgraded.add(path)
        db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        db.execute("PRAGMA journal_mode = WAL")
    # A commit waits for no disk sync: a power cut may lose the latest writes, never the database.
    db.execute("PRAGMA synchronous = NORMAL")
    return db
