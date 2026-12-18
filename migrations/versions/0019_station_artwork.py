"""Persist discovered station images; requests no longer fetch station websites."""

from alembic import op

from app.models import StationArtwork

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade():
    StationArtwork.__table__.create(op.get_bind())


def downgrade():
    StationArtwork.__table__.drop(op.get_bind())
