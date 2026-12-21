"""Blacklist applied to each prepared view, so a change no longer recounts it."""

import hashlib

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ranking_exclusions",
        sa.Column("period", sa.String(8), primary_key=True),
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("artist_normalized", sa.Text, nullable=False),
        sa.Column("title_normalized", sa.Text, nullable=False),
    )
    connection = op.get_bind()
    exclusions = connection.execute(
        sa.text("SELECT id, artist_normalized, title_normalized FROM global_exclusions ORDER BY id")
    ).all()
    revision_now = hashlib.sha256("".join(row.id for row in exclusions).encode()).hexdigest()
    # Views prepared under the current blacklist record it; any other view is
    # recounted by the preparer, as before.
    periods = connection.execute(
        sa.text("SELECT period FROM ranking_states WHERE exclusion_revision = :revision"),
        {"revision": revision_now},
    ).scalars()
    rows = [
        {
            "period": period,
            "id": row.id,
            "artist_normalized": row.artist_normalized,
            "title_normalized": row.title_normalized,
        }
        for period in periods
        for row in exclusions
    ]
    if rows:
        connection.execute(
            sa.text(
                "INSERT INTO ranking_exclusions (period, id, artist_normalized, title_normalized) "
                "VALUES (:period, :id, :artist_normalized, :title_normalized)"
            ),
            rows,
        )


def downgrade():
    op.drop_table("ranking_exclusions")
