import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    with op.batch_alter_table("notes", recreate="always") as notes:
        notes.add_column(sa.Column("tag", sa.Text()))
    op.execute("UPDATE notes SET tag = 'kept'")
