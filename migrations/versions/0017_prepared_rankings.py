"""Transactional hourly counters and durable prepared rankings."""

import sqlalchemy as sa
from alembic import op

from app.services.play_counts import TABLE as PLAY_COUNTS
from app.services.play_counts import backfill, install
from app.services.sqlite_runtime import prepare_temp_directory

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    prepare_temp_directory()
    PLAY_COUNTS.create(connection)
    # Tables as they were at this revision; later revisions change them.
    op.create_table(
        "ranking_states",
        sa.Column("period", sa.String(8), primary_key=True),
        sa.Column("calculated_at", sa.DateTime()),
        sa.Column("exclusion_revision", sa.String(64)),
        sa.Column("generation", sa.String(32)),
    )
    op.create_table(
        "ranking_counts",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("period", sa.String(8)),
        sa.Column("generation", sa.String(32)),
        sa.Column("station_id", sa.Integer),
        sa.Column("track_id", sa.String(64), nullable=True),
        sa.Column("artist", sa.String(300), nullable=True),
        sa.Column("title", sa.String(500)),
        sa.Column("plays", sa.Integer),
    )
    op.create_index("ix_ranking_counts_generation", "ranking_counts", ["generation"])
    op.create_index(
        "ix_ranking_counts_period_generation",
        "ranking_counts",
        ["period", "generation", "station_id"],
    )
    install(connection)
    backfill(connection)


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "sqlite":
        for name in ("insert", "delete", "update"):
            connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS plays_count_{name}")
    op.drop_table("ranking_counts")
    op.drop_table("ranking_states")
    PLAY_COUNTS.drop(connection)
