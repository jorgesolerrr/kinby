# Alembic upgrades the instance and hub databases

The instance creates missing tables on connection. The hub checks columns and rebuilds tables by hand. Neither records which changes a database has already received. A failed upgrade can leave the operator unsure which image can open the data.

## Decision

Run Alembic at startup with one linear revision history for the instance and another for the hub registry. Keep application queries in sqlite3. Handwrite and freeze each revision. Alembic's batch operations handle SQLite table rebuilds. A custom runner would leave those rebuilds to us. We have no need for ORM mappings or schema autogeneration.

An empty database runs the whole history. The baseline recognizes existing unversioned layouts and preserves the hub's older upgrade paths. Refuse unknown or newer revisions before writing. LangGraph owns its own checkpoint database.

Before upgrading an existing database, make a consistent SQLite backup. Keep the previous backup until its replacement succeeds. Run all pending revisions and version changes in one explicit transaction per database. SQLite transaction handling must cover DDL, including table copies. On failure, roll back, refuse startup and report the revision and cause. The operator controls restoration. There are no downgrade scripts.

CI upgrades populated fixtures from the unversioned baseline and every shipped schema. It compares each result with a fresh install and checks the data. A failed upgrade must leave the original schema, revision and rows intact.
