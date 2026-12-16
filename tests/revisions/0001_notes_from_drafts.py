from alembic import op

revision = "0001"
down_revision = None

legacy_columns = {"notes": ("title",), "drafts": ("id", "body")}


def upgrade() -> None:
    op.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
    columns = {row[1] for row in op.get_bind().exec_driver_sql("PRAGMA table_info(notes)")}
    if "title" in columns:
        op.execute("ALTER TABLE notes DROP COLUMN title")
    op.execute("DROP TABLE IF EXISTS drafts")
