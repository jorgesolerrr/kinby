"""The instance database as kinby made it before Alembic. Each table and index is made only when
missing, so a database from before reminders or waiting deliveries gains them here."""

from alembic import op

revision = "0001"
down_revision = None

_DELIVERY_ID = "json_extract(payload, '$.delivery.delivery_id')"


def upgrade() -> None:
    # An event's key is its thread and sequence. Its rowid keeps the order events were appended in.
    op.execute(
        """CREATE TABLE IF NOT EXISTS events (
    thread_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    turn_id TEXT NOT NULL,
    type TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (thread_id, sequence)
)"""
    )
    op.execute("CREATE INDEX IF NOT EXISTS events_by_turn ON events (turn_id)")
    op.execute("CREATE INDEX IF NOT EXISTS events_by_type ON events (type, timestamp)")
    op.execute(
        f"CREATE INDEX IF NOT EXISTS events_by_delivery ON events ({_DELIVERY_ID}) "
        "WHERE type = 'signal.received'"
    )
    op.execute(
        """CREATE TABLE IF NOT EXISTS heads (
    thread_id TEXT PRIMARY KEY,
    sequence INTEGER NOT NULL,
    last_activity_at TEXT NOT NULL
)"""
    )
    op.execute(
        """CREATE TABLE IF NOT EXISTS waiting_deliveries (
    turn_id TEXT PRIMARY KEY,
    body TEXT NOT NULL
)"""
    )
    op.execute(
        """CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY,
    title TEXT,
    created_at TEXT NOT NULL,
    archived INTEGER NOT NULL
)"""
    )
    op.execute(
        """CREATE TABLE IF NOT EXISTS reminders (
    id TEXT PRIMARY KEY,
    prompt TEXT NOT NULL,
    title TEXT,
    target_thread_id TEXT,
    due_at TEXT NOT NULL,
    timezone TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,
    fired_at TEXT,
    fired_thread_id TEXT,
    fired_turn_id TEXT,
    failure_reason TEXT
)"""
    )
    op.execute("CREATE INDEX IF NOT EXISTS reminders_by_due ON reminders (status, due_at)")
    op.execute(
        """CREATE TABLE IF NOT EXISTS config_changes (
    file TEXT NOT NULL,
    change TEXT NOT NULL
)"""
    )
    op.execute(
        """CREATE TABLE IF NOT EXISTS recalls (
    run_id TEXT NOT NULL,
    recall TEXT NOT NULL
)"""
    )
