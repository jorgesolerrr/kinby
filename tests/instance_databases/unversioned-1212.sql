CREATE TABLE IF NOT EXISTS events (
    thread_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    turn_id TEXT NOT NULL,
    type TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (thread_id, sequence)
);
CREATE INDEX IF NOT EXISTS events_by_turn ON events (turn_id);
CREATE INDEX IF NOT EXISTS events_by_type ON events (type, timestamp);
CREATE INDEX IF NOT EXISTS events_by_delivery ON events (json_extract(payload, '$.delivery.delivery_id'))
    WHERE type = 'signal.received';
CREATE TABLE IF NOT EXISTS heads (
    thread_id TEXT PRIMARY KEY,
    sequence INTEGER NOT NULL,
    last_activity_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS waiting_deliveries (
    turn_id TEXT PRIMARY KEY,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY,
    title TEXT,
    created_at TEXT NOT NULL,
    archived INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS config_changes (
    file TEXT NOT NULL,
    change TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS recalls (
    run_id TEXT NOT NULL,
    recall TEXT NOT NULL
);
