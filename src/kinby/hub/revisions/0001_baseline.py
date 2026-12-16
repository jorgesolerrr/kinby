"""The hub registry as kinby made it before Alembic, and the upgrades kinby ran on each open of an
older registry. Each table, column and index is made only when missing."""

import json

from alembic import op

revision = "0001"
down_revision = None

#: The tables and columns of older registries that this revision drops.
legacy_columns = {
    "instances": (
        "package_id",
        "package_distribution",
        "package_version",
        "package_image_recipe",
        "package_commit_url",
        "package_commit_sha",
    ),
    "image_artifacts": ("package_selection",),
    "operations": ("selection",),
    "package_descriptions": ("selection", "image_id", "description"),
    "factory_members": ("instance_id", "factory", "name", "recipe", "setup", "baseline"),
}

_TABLES = (
    """CREATE TABLE IF NOT EXISTS instances (
                    id TEXT PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE,
                    manifest_id TEXT NOT NULL,
                    persona_name TEXT,
                    requested_revision TEXT NOT NULL,
                    source_revision TEXT,
                    image_id TEXT,
                    intended_state TEXT NOT NULL,
                    runtime_id TEXT NOT NULL UNIQUE,
                    prepared INTEGER NOT NULL DEFAULT 0,
                    avatar_shape TEXT,
                    avatar_color TEXT
                )""",
    """CREATE TABLE IF NOT EXISTS storage (
                    instance_id TEXT NOT NULL REFERENCES instances(id),
                    kind TEXT NOT NULL,
                    source TEXT NOT NULL,
                    destination TEXT NOT NULL,
                    writable INTEGER NOT NULL,
                    PRIMARY KEY (instance_id, destination)
                )""",
    """CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY,
                    instance_id TEXT REFERENCES instances(id),
                    kind TEXT NOT NULL,
                    state TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    login_id TEXT
                )""",
    """CREATE TABLE IF NOT EXISTS operation_steps (
                    operation_id TEXT NOT NULL REFERENCES operations(id),
                    position INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    state TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    prompt_url TEXT,
                    prompt_code TEXT,
                    PRIMARY KEY (operation_id, name)
                )""",
    # Names only: the value lives in the instance's .env (ADR 0095).
    """CREATE TABLE IF NOT EXISTS secret_links (
                    instance_id TEXT NOT NULL REFERENCES instances(id),
                    variable TEXT NOT NULL,
                    hub_secret TEXT NOT NULL,
                    PRIMARY KEY (instance_id, variable)
                )""",
    """CREATE TABLE IF NOT EXISTS logins (
                    instance_id TEXT NOT NULL REFERENCES instances(id),
                    login_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    changed_at TEXT NOT NULL,
                    PRIMARY KEY (instance_id, login_id)
                )""",
    """CREATE TABLE IF NOT EXISTS image_artifacts (
                    input_key TEXT PRIMARY KEY,
                    image_id TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    dependency_id TEXT NOT NULL,
                    base_images TEXT NOT NULL,
                    dependencies TEXT NOT NULL
                )""",
    """CREATE TABLE IF NOT EXISTS image_descriptions (
                    image_id TEXT PRIMARY KEY,
                    setup TEXT NOT NULL
                )""",
    """CREATE TABLE IF NOT EXISTS update_candidates (
                    instance_id TEXT PRIMARY KEY REFERENCES instances(id),
                    requested_revision TEXT NOT NULL,
                    source_revision TEXT NOT NULL,
                    image_id TEXT NOT NULL
                )""",
    """CREATE TABLE IF NOT EXISTS hub_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )""",
    """CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY
                )""",
    """CREATE TABLE IF NOT EXISTS workbenches (
                    instance_id TEXT PRIMARY KEY REFERENCES instances(id),
                    recipe TEXT,
                    workspace_source TEXT,
                    named_values TEXT NOT NULL,
                    commands TEXT NOT NULL DEFAULT '{}',
                    logins TEXT NOT NULL DEFAULT '[]',
                    browser INTEGER NOT NULL DEFAULT 0
                )""",
    """CREATE TABLE IF NOT EXISTS lines (
                    id TEXT PRIMARY KEY,
                    factory TEXT NOT NULL,
                    workbench_id TEXT NOT NULL REFERENCES instances(id),
                    owner_id TEXT NOT NULL REFERENCES instances(id),
                    model TEXT,
                    usd_per_day REAL,
                    UNIQUE (factory, workbench_id)
                )""",
    # The line whose intake takes the deliveries to an instance's signal path, by the instance with
    # a factory role converted into the line's workbench, so its webhook keeps its address.
    """CREATE TABLE IF NOT EXISTS signal_lines (
                    instance_id TEXT PRIMARY KEY REFERENCES instances(id),
                    line_id TEXT NOT NULL
                )""",
    """CREATE TABLE IF NOT EXISTS factory_runs (
                    id TEXT PRIMARY KEY,
                    factory TEXT NOT NULL,
                    instance_id TEXT,
                    work_item TEXT NOT NULL,
                    status TEXT NOT NULL,
                    step TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )""",
    """CREATE TABLE IF NOT EXISTS step_attempts (
                    run_id TEXT NOT NULL REFERENCES factory_runs(id),
                    step TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    ending TEXT,
                    outcome TEXT,
                    result_values TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    PRIMARY KEY (run_id, step, attempt)
                )""",
    # Each time a run moved to done, cancelled or needs_human, for the hub to tell the instance that
    # handed it in.
    """CREATE TABLE IF NOT EXISTS run_stops (
                    run_id TEXT NOT NULL REFERENCES factory_runs(id),
                    generation INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    -- The rowid of the run's last attempt by then. The next stop tells the ones
                    -- after it.
                    last_attempt INTEGER NOT NULL,
                    told INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (run_id, generation)
                )""",
    """CREATE TABLE IF NOT EXISTS channels (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    -- A secret setting holds the name of the hub secret with its value.
                    settings TEXT NOT NULL,
                    enabled INTEGER NOT NULL,
                    paired_user TEXT,
                    pairing_code TEXT,
                    pairing_expires_at TEXT,
                    last_sent_at TEXT,
                    last_error TEXT,
                    last_error_at TEXT
                )""",
    """CREATE TABLE IF NOT EXISTS channel_mutes (
                    channel_id TEXT NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
                    instance_id TEXT NOT NULL,
                    PRIMARY KEY (channel_id, instance_id)
                )""",
    """CREATE TABLE IF NOT EXISTS notifications (
                    id TEXT PRIMARY KEY,
                    instance_id TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    -- Null for a notification kinby raised itself, such as an instance notice.
                    thread_id TEXT,
                    header TEXT NOT NULL,
                    title TEXT NOT NULL,
                    text TEXT NOT NULL,
                    link TEXT,
                    options TEXT NOT NULL,
                    raised_at TEXT NOT NULL,
                    UNIQUE (instance_id, source_key)
                )""",
    """CREATE TABLE IF NOT EXISTS notification_deliveries (
                    notification_id TEXT NOT NULL REFERENCES notifications(id),
                    channel_id TEXT NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt TEXT NOT NULL,
                    sent_ref TEXT,
                    last_error TEXT,
                    PRIMARY KEY (notification_id, channel_id)
                )""",
    """CREATE TABLE IF NOT EXISTS replies (
                    id TEXT PRIMARY KEY,
                    notification_id TEXT NOT NULL REFERENCES notifications(id),
                    -- Null for a reply from the web app, or once the channel is deleted.
                    channel_id TEXT REFERENCES channels(id) ON DELETE SET NULL,
                    -- One of the notification's options. Null for "Mute this instance".
                    option TEXT,
                    received_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    outcome TEXT,
                    -- Set while the turn it starts is asked for, so no restart asks twice.
                    calling INTEGER NOT NULL DEFAULT 0
                )""",
    # Kept when the user deletes the skill, so the hub never copies it again.
    """CREATE TABLE IF NOT EXISTS shipped_skills (
                    name TEXT PRIMARY KEY,
                    hash TEXT NOT NULL
                )""",
    """CREATE TABLE IF NOT EXISTS git_skills (
                    name TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    path TEXT NOT NULL,
                    ref TEXT,
                    git_commit TEXT NOT NULL,
                    hash TEXT NOT NULL
                )""",
)

# After the rebuilds, which drop a rebuilt table's indexes.
_INDEXES = (
    "CREATE INDEX IF NOT EXISTS operations_by_instance ON operations (instance_id)",
    "CREATE INDEX IF NOT EXISTS operations_by_state ON operations (state)",
    "CREATE INDEX IF NOT EXISTS factory_runs_by_status ON factory_runs (status)",
    "CREATE INDEX IF NOT EXISTS factory_runs_by_factory ON factory_runs (factory, status)",
    "CREATE INDEX IF NOT EXISTS factory_runs_by_instance ON factory_runs (instance_id, work_item)",
    "CREATE INDEX IF NOT EXISTS factory_runs_by_creation ON factory_runs (instance_id, created_at)",
    "CREATE INDEX IF NOT EXISTS factory_runs_by_line_creation "
    "ON factory_runs (line_id, created_at)",
    "CREATE INDEX IF NOT EXISTS factory_runs_by_ended_call ON factory_runs (ended_call)",
    "CREATE INDEX IF NOT EXISTS step_attempts_by_run ON step_attempts (run_id)",
    "CREATE INDEX IF NOT EXISTS run_stops_by_told ON run_stops (told)",
    "CREATE INDEX IF NOT EXISTS notifications_by_instance ON notifications (instance_id)",
    "CREATE INDEX IF NOT EXISTS notifications_raised_by_instance "
    "ON notifications (instance_id, raised_at)",
    "CREATE INDEX IF NOT EXISTS notifications_by_thread ON notifications (thread_id)",
    "CREATE INDEX IF NOT EXISTS notification_deliveries_by_status "
    "ON notification_deliveries (status)",
    "CREATE INDEX IF NOT EXISTS notification_deliveries_by_message "
    "ON notification_deliveries (channel_id, sent_ref)",
    "CREATE INDEX IF NOT EXISTS replies_by_notification ON replies (notification_id)",
    "CREATE INDEX IF NOT EXISTS replies_by_status ON replies (status)",
)


def upgrade() -> None:
    for table in _TABLES:
        op.execute(table)
    _add_columns("instances", {"avatar_shape": "TEXT", "avatar_color": "TEXT"})
    _add_columns(
        "factory_runs",
        {
            # The last attempt before the user restarted the run. Later ones count toward retries
            # and send-backs.
            "restarted_after": "INTEGER NOT NULL DEFAULT 0",
            # Whether the run's needs_human report was delivered. Reset each time the run moves to
            # needs_human, so a restart resends only an undelivered report.
            "reported": "INTEGER NOT NULL DEFAULT 0",
            # Bumped each time the run stops, so a report still in flight for an earlier stop can
            # never mark a later stop as reported.
            "stop_generation": "INTEGER NOT NULL DEFAULT 0",
            "instance_id": "TEXT",
            # When a run parked until its plan window resets tries its step again.
            "wakes_at": "TEXT",
            # Set while the factory's ended call for the run is still to make. A run that ended
            # before the call existed owes none.
            "ended_call": "INTEGER NOT NULL DEFAULT 0",
            # The line it runs on. Null for a run made before lines, whose steps ran in instances.
            "line_id": "TEXT",
            # What the user wrote when they last sent the run back. Null when they wrote nothing.
            "notes": "TEXT",
            # The factory version the run started on. Null for a run started before runs kept
            # one, which reads the latest.
            "version": "TEXT",
            # The earliest step skipped over by ``when`` since the run's last attempt, so result
            # invalidation keeps the skipped boundary.
            "skipped_from": "TEXT",
        },
    )
    # A run that stopped before stops were recorded gets its latest stop as told, so its next stop
    # tells only the attempts after it.
    op.execute(
        """INSERT INTO run_stops (run_id, generation, status, last_attempt, told)
SELECT id, stop_generation, status, (
    SELECT COALESCE(MAX(rowid), 0) FROM step_attempts WHERE step_attempts.run_id = factory_runs.id
), 1
FROM factory_runs
WHERE stop_generation > 0
    AND NOT EXISTS (SELECT 1 FROM run_stops WHERE run_stops.run_id = factory_runs.id)"""
    )
    # A run stored before runs recorded their instance belongs to the newest instance that held a
    # role of its factory, which reads it through the hub.
    if "factory_members" in _tables():
        op.execute(
            """UPDATE factory_runs SET instance_id = (
    SELECT factory_members.instance_id FROM factory_members
    JOIN instances ON instances.id = factory_members.instance_id
    WHERE factory_members.factory = factory_runs.factory
    ORDER BY instances.rowid DESC LIMIT 1
)
WHERE instance_id IS NULL"""
        )
    _add_columns(
        "step_attempts",
        {
            "session": "TEXT",
            # What an attempt on a workbench spent, as JSON. Null for any other.
            "usage": "TEXT",
            # The approval an asked attempt's turn parked on, and the user's answer to it, as
            # JSON. Null for any other.
            "ask": "TEXT",
            "answer": "TEXT",
            # The ids of the views an attempt wrote to its run's instance, as JSON.
            "views": "TEXT NOT NULL DEFAULT '[]'",
            # The factory version the attempt ran, its run's. Null when the run kept none.
            "version": "TEXT",
            # The earliest step skipped over by ``when`` on the way into this attempt.
            "skipped_from": "TEXT",
            # The engine and model an agent step's attempt ran on, and when the plan window of a
            # limited attempt resets. Null for any other.
            "engine": "TEXT",
            "model": "TEXT",
            "resets_at": "TEXT",
        },
    )
    # The factory role each instance picked, from before factories ran on workbenches.
    op.execute("DROP TABLE IF EXISTS factory_members")
    # Null for a git skill added before the hub recorded the hash it landed with.
    _add_columns("git_skills", {"hash": "TEXT"})
    _add_columns(
        "workbenches",
        {
            "commands": "TEXT NOT NULL DEFAULT '{}'",
            "logins": "TEXT NOT NULL DEFAULT '[]'",
            "browser": "INTEGER NOT NULL DEFAULT 0",
        },
    )
    # The owner's routine that runs the line's intake. Null when its factory declares none.
    _add_columns("lines", {"intake": "TEXT"})
    _add_columns("operation_steps", {"prompt_url": "TEXT", "prompt_code": "TEXT"})
    _let_operations_stand_alone()
    _let_notifications_go_without_a_thread()
    # After the rebuilds, which copy only the columns their tables had before.
    _add_columns(
        "operations",
        # The instance that asked the hub for the operation. Null for one the user started.
        {"login_id": "TEXT", "requester": "TEXT"},
    )
    _add_columns(
        "notifications",
        {
            # The approval a notification's options answer, as JSON. Null for any other.
            "approval": "TEXT",
            # The run stop a notification's options answer. Null for any other.
            "run_id": "TEXT",
            "stop_generation": "INTEGER",
        },
    )
    _drop_packages()
    for index in _INDEXES:
        op.execute(index)


def _let_operations_stand_alone() -> None:
    """Rebuild an operations table from before preparations, whose rows all name an instance.

    SQLite cannot drop a NOT NULL constraint in place. The copy keeps every row in order.
    """
    if not _columns("operations")["instance_id"]:
        return
    op.execute(
        """CREATE TABLE operations_standing_alone (
                    id TEXT PRIMARY KEY,
                    instance_id TEXT REFERENCES instances(id),
                    kind TEXT NOT NULL,
                    state TEXT NOT NULL,
                    detail TEXT NOT NULL
                )"""
    )
    op.execute(
        "INSERT INTO operations_standing_alone (id, instance_id, kind, state, detail) "
        "SELECT id, instance_id, kind, state, detail FROM operations ORDER BY rowid"
    )
    op.execute("DROP TABLE operations")
    op.execute("ALTER TABLE operations_standing_alone RENAME TO operations")


def _let_notifications_go_without_a_thread() -> None:
    """Rebuild a notifications table from before instance notices, whose rows all name a thread.

    SQLite cannot drop a NOT NULL constraint in place. The copy keeps every row in order, and the
    deliveries and replies that reference a notification still find it by its id.
    """
    if not _columns("notifications")["thread_id"]:
        return
    op.execute(
        """CREATE TABLE notifications_without_a_thread (
                    id TEXT PRIMARY KEY,
                    instance_id TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    thread_id TEXT,
                    header TEXT NOT NULL,
                    title TEXT NOT NULL,
                    text TEXT NOT NULL,
                    link TEXT,
                    options TEXT NOT NULL,
                    raised_at TEXT NOT NULL,
                    UNIQUE (instance_id, source_key)
                )"""
    )
    op.execute(
        "INSERT INTO notifications_without_a_thread (id, instance_id, source_key, thread_id, "
        "header, title, text, link, options, raised_at) "
        "SELECT id, instance_id, source_key, thread_id, header, title, text, link, options, "
        "raised_at FROM notifications ORDER BY rowid"
    )
    op.execute("DROP TABLE notifications")
    op.execute("ALTER TABLE notifications_without_a_thread RENAME TO notifications")


def _drop_packages() -> None:
    """Drop what a registry from before factories kept about packages.

    Every instance keeps its record. Of the descriptions, only the base image's still describes
    something an instance can be created from.
    """
    for table in ("instances", "image_artifacts", "operations"):
        existing = _columns(table)
        for column in legacy_columns[table]:
            if column in existing:
                op.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    if "package_descriptions" not in _tables():
        return
    row = (
        op.get_bind()
        .exec_driver_sql(
            "SELECT image_id, description FROM package_descriptions WHERE selection = 'null'"
        )
        .first()
    )
    if row is not None:
        described = json.loads(row[1])
        setup = {"setup_fields": described["setup_fields"], "logins": described.get("logins", [])}
        op.get_bind().exec_driver_sql(
            "INSERT OR IGNORE INTO image_descriptions (image_id, setup) VALUES (?, ?)",
            (row[0], json.dumps(setup, separators=(",", ":"))),
        )
    op.execute("DROP TABLE package_descriptions")


def _tables() -> set[str]:
    return set(op.get_bind().exec_driver_sql("SELECT name FROM sqlite_master").scalars())


def _columns(table: str) -> dict[str, bool]:
    """Each column of *table*, by name, and whether it is NOT NULL."""
    rows = op.get_bind().exec_driver_sql(f"PRAGMA table_info({table})")
    return {row[1]: bool(row[3]) for row in rows}


def _add_columns(table: str, columns: dict[str, str]) -> None:
    existing = _columns(table)
    for name, declaration in columns.items():
        if name not in existing:
            op.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
