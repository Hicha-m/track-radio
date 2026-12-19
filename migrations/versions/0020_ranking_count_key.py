"""Index prepared ranking rows by key so the preparer writes only changed counts."""

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

OLD = ("ix_ranking_counts_period_generation", ["period", "generation", "station_id"])
NEW = (
    "ix_ranking_counts_key",
    ["period", "generation", "station_id", "track_id", "artist", "title", "plays"],
)


def _replace(remove, add):
    # 0017 creates the table from the current model, so either index may exist.
    names = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("ranking_counts")}
    if remove[0] in names:
        op.drop_index(remove[0], table_name="ranking_counts")
    if add[0] not in names:
        op.create_index(add[0], "ranking_counts", add[1])


def upgrade():
    _replace(OLD, NEW)


def downgrade():
    _replace(NEW, OLD)
