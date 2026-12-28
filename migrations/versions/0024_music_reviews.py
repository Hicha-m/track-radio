"""Music or not: what the rules rejected or doubted, and the administrator's decisions."""

import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "music_reviews",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("artist", sa.String(300)),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("station_id", sa.Integer, sa.ForeignKey("stations.id", ondelete="SET NULL")),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("reason", sa.String(40)),
        sa.Column("manual", sa.Boolean, nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_music_reviews_queue", "music_reviews", ["manual", "kind", "last_seen_at"])


def downgrade():
    op.drop_table("music_reviews")
