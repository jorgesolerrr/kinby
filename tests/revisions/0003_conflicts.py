from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    # OR ROLLBACK makes SQLite end the whole transaction itself before the error reaches Alembic.
    op.execute("INSERT OR ROLLBACK INTO notes (id, body) VALUES (1, 'twice')")
