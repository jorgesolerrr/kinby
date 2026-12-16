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
CREATE TABLE factory_members (
                    instance_id TEXT PRIMARY KEY REFERENCES instances(id),
                    factory TEXT NOT NULL,
                    name TEXT NOT NULL,
                    recipe TEXT,
                    setup TEXT NOT NULL,
                    baseline TEXT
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
                , restarted_after INTEGER NOT NULL DEFAULT 0, reported INTEGER NOT NULL DEFAULT 0, stop_generation INTEGER NOT NULL DEFAULT 0, wakes_at TEXT, ended_call INTEGER NOT NULL DEFAULT 0);
CREATE TABLE step_attempts (
                    run_id TEXT NOT NULL REFERENCES factory_runs(id),
                    step TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    ending TEXT,
                    outcome TEXT,
                    result_values TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT, session TEXT,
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
                    thread_id TEXT NOT NULL,
                    header TEXT NOT NULL,
                    title TEXT NOT NULL,
                    text TEXT NOT NULL,
                    link TEXT,
                    options TEXT NOT NULL,
                    raised_at TEXT NOT NULL,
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
