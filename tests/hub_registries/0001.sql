CREATE TABLE instances (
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
                );
CREATE TABLE storage (
                    instance_id TEXT NOT NULL REFERENCES instances(id),
                    kind TEXT NOT NULL,
                    source TEXT NOT NULL,
                    destination TEXT NOT NULL,
                    writable INTEGER NOT NULL,
                    PRIMARY KEY (instance_id, destination)
                );
CREATE TABLE operations (
                    id TEXT PRIMARY KEY,
                    instance_id TEXT REFERENCES instances(id),
                    kind TEXT NOT NULL,
                    state TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    login_id TEXT
                , requester TEXT);
CREATE TABLE operation_steps (
                    operation_id TEXT NOT NULL REFERENCES operations(id),
                    position INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    state TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    prompt_url TEXT,
                    prompt_code TEXT,
                    PRIMARY KEY (operation_id, name)
                );
CREATE TABLE secret_links (
                    instance_id TEXT NOT NULL REFERENCES instances(id),
                    variable TEXT NOT NULL,
                    hub_secret TEXT NOT NULL,
                    PRIMARY KEY (instance_id, variable)
                );
CREATE TABLE logins (
                    instance_id TEXT NOT NULL REFERENCES instances(id),
                    login_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    changed_at TEXT NOT NULL,
                    PRIMARY KEY (instance_id, login_id)
                );
CREATE TABLE image_artifacts (
                    input_key TEXT PRIMARY KEY,
                    image_id TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    dependency_id TEXT NOT NULL,
                    base_images TEXT NOT NULL,
                    dependencies TEXT NOT NULL
                );
CREATE TABLE image_descriptions (
                    image_id TEXT PRIMARY KEY,
                    setup TEXT NOT NULL
                );
CREATE TABLE update_candidates (
                    instance_id TEXT PRIMARY KEY REFERENCES instances(id),
                    requested_revision TEXT NOT NULL,
                    source_revision TEXT NOT NULL,
                    image_id TEXT NOT NULL
                );
CREATE TABLE hub_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
CREATE TABLE sessions (
                    token_hash TEXT PRIMARY KEY
                );
CREATE TABLE workbenches (
                    instance_id TEXT PRIMARY KEY REFERENCES instances(id),
                    recipe TEXT,
                    workspace_source TEXT,
                    named_values TEXT NOT NULL,
                    commands TEXT NOT NULL DEFAULT '{}',
                    logins TEXT NOT NULL DEFAULT '[]',
                    browser INTEGER NOT NULL DEFAULT 0
                );
CREATE TABLE lines (
                    id TEXT PRIMARY KEY,
                    factory TEXT NOT NULL,
                    workbench_id TEXT NOT NULL REFERENCES instances(id),
                    owner_id TEXT NOT NULL REFERENCES instances(id),
                    model TEXT,
                    usd_per_day REAL, intake TEXT,
                    UNIQUE (factory, workbench_id)
                );
CREATE TABLE signal_lines (
                    instance_id TEXT PRIMARY KEY REFERENCES instances(id),
                    line_id TEXT NOT NULL
                );
CREATE TABLE factory_runs (
                    id TEXT PRIMARY KEY,
                    factory TEXT NOT NULL,
                    instance_id TEXT,
                    work_item TEXT NOT NULL,
                    status TEXT NOT NULL,
                    step TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                , restarted_after INTEGER NOT NULL DEFAULT 0, reported INTEGER NOT NULL DEFAULT 0, stop_generation INTEGER NOT NULL DEFAULT 0, wakes_at TEXT, ended_call INTEGER NOT NULL DEFAULT 0, line_id TEXT, notes TEXT, version TEXT, skipped_from TEXT);
CREATE TABLE step_attempts (
                    run_id TEXT NOT NULL REFERENCES factory_runs(id),
                    step TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    ending TEXT,
                    outcome TEXT,
                    result_values TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT, session TEXT, usage TEXT, ask TEXT, answer TEXT, views TEXT NOT NULL DEFAULT '[]', version TEXT, skipped_from TEXT, engine TEXT, model TEXT, resets_at TEXT,
                    PRIMARY KEY (run_id, step, attempt)
                );
CREATE TABLE run_stops (
                    run_id TEXT NOT NULL REFERENCES factory_runs(id),
                    generation INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    -- The rowid of the run's last attempt by then. The next stop tells the ones
                    -- after it.
                    last_attempt INTEGER NOT NULL,
                    told INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (run_id, generation)
                );
CREATE TABLE channels (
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
                );
CREATE TABLE channel_mutes (
                    channel_id TEXT NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
                    instance_id TEXT NOT NULL,
                    PRIMARY KEY (channel_id, instance_id)
                );
CREATE TABLE notifications (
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
                    raised_at TEXT NOT NULL, approval TEXT, run_id TEXT, stop_generation INTEGER,
                    UNIQUE (instance_id, source_key)
                );
CREATE TABLE notification_deliveries (
                    notification_id TEXT NOT NULL REFERENCES notifications(id),
                    channel_id TEXT NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt TEXT NOT NULL,
                    sent_ref TEXT,
                    last_error TEXT,
                    PRIMARY KEY (notification_id, channel_id)
                );
CREATE TABLE replies (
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
                );
CREATE TABLE shipped_skills (
                    name TEXT PRIMARY KEY,
                    hash TEXT NOT NULL
                );
CREATE TABLE git_skills (
                    name TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    path TEXT NOT NULL,
                    ref TEXT,
                    git_commit TEXT NOT NULL,
                    hash TEXT NOT NULL
                );
CREATE INDEX operations_by_instance ON operations (instance_id);
CREATE INDEX operations_by_state ON operations (state);
CREATE INDEX factory_runs_by_status ON factory_runs (status);
CREATE INDEX factory_runs_by_factory ON factory_runs (factory, status);
CREATE INDEX factory_runs_by_instance ON factory_runs (instance_id, work_item);
CREATE INDEX factory_runs_by_creation ON factory_runs (instance_id, created_at);
CREATE INDEX factory_runs_by_line_creation ON factory_runs (line_id, created_at);
CREATE INDEX factory_runs_by_ended_call ON factory_runs (ended_call);
CREATE INDEX step_attempts_by_run ON step_attempts (run_id);
CREATE INDEX run_stops_by_told ON run_stops (told);
CREATE INDEX notifications_by_instance ON notifications (instance_id);
CREATE INDEX notifications_raised_by_instance ON notifications (instance_id, raised_at);
CREATE INDEX notifications_by_thread ON notifications (thread_id);
CREATE INDEX notification_deliveries_by_status ON notification_deliveries (status);
CREATE INDEX notification_deliveries_by_message ON notification_deliveries (channel_id, sent_ref);
CREATE INDEX replies_by_notification ON replies (notification_id);
CREATE INDEX replies_by_status ON replies (status);
CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL, CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num));
INSERT INTO alembic_version VALUES ('0001');
