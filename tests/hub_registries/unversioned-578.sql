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
                    package_id TEXT,
                    package_distribution TEXT,
                    package_version TEXT,
                    package_image_recipe TEXT,
                    package_commit_url TEXT,
                    package_commit_sha TEXT,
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
                    selection TEXT,
                    login_id TEXT
                );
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
                    dependencies TEXT NOT NULL,
                    package_selection TEXT
                );
CREATE TABLE package_descriptions (
                    selection TEXT PRIMARY KEY,
                    image_id TEXT NOT NULL,
                    description TEXT NOT NULL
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
                    setup TEXT NOT NULL
                );
