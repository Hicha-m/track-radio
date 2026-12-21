"""Journal of play changes for incremental rankings; drop the hourly counters.

play_counts held about one row per play (a third of the database) and every
preparation re-read it: the preparer now applies the journaled changes only."""

import sqlalchemy as sa
from alembic import op

from app.services import play_counts, ranking_changes

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    op.create_table(
        "ranking_changes",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("station_id", sa.Integer, nullable=False),
        sa.Column("track_id", sa.String(64), nullable=True),
        sa.Column("artist", sa.String(300), nullable=True),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("delta", sa.Integer, nullable=False),
        sqlite_autoincrement=True,
    )
    # Existing views have no journal position: each period is recounted once.
    op.add_column("ranking_states", sa.Column("change_id", sa.Integer, nullable=True))
    ranking_changes.install(connection)
    play_counts.uninstall(connection)
    play_counts.TABLE.drop(connection, checkfirst=True)


def downgrade():
    connection = op.get_bind()
    play_counts.TABLE.create(connection, checkfirst=True)
    play_counts.install(connection)
    play_counts.backfill(connection)
    ranking_changes.uninstall(connection)
    with op.batch_alter_table("ranking_states") as batch:
        batch.drop_column("change_id")
    op.drop_table("ranking_changes")
