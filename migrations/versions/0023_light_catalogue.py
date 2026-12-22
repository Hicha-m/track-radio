"""Light catalogue rows, totals by title and station, no redundant index on plays.

SQLite reads a row in column order and follows a chain of pages for long values. The
catalogue kept its state after about 26 KiB of candidates and lyrics proposals: finding
the few entries to enrich read the whole catalogue, every 20 seconds."""

import json

import sqlalchemy as sa
from alembic import op

from app.services import track_totals
from app.services.packed_json import pack, unpack

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

SMALL = """
    id VARCHAR(64) NOT NULL PRIMARY KEY,
    artist VARCHAR(300),
    title VARCHAR(500) NOT NULL,
    status VARCHAR(20) NOT NULL,
    provider VARCHAR(20) NOT NULL,
    manual BOOLEAN NOT NULL,
    automatic_done BOOLEAN DEFAULT 0 NOT NULL,
    lyrics_status VARCHAR(20) DEFAULT 'pending' NOT NULL,
    revision INTEGER DEFAULT '0' NOT NULL,
    primary_genre VARCHAR(100),
    checked_at DATETIME,
    retry_at DATETIME,
    temporary_cover_url TEXT,
    selected JSON,
    lyrics JSON,
"""
NEW = (
    f"CREATE TABLE track_metadata_new ({SMALL}"
    "candidates TEXT NOT NULL, lyrics_candidates TEXT NOT NULL, "
    "attempts TEXT DEFAULT '{}' NOT NULL)"
)
OLD = """CREATE TABLE track_metadata_new (
    id VARCHAR(64) NOT NULL PRIMARY KEY, artist VARCHAR(300), title VARCHAR(500) NOT NULL,
    status VARCHAR(20) NOT NULL, provider VARCHAR(20) NOT NULL, selected JSON,
    candidates JSON NOT NULL, lyrics JSON, lyrics_candidates JSON NOT NULL,
    manual BOOLEAN NOT NULL, checked_at DATETIME, retry_at DATETIME,
    lyrics_status VARCHAR(20) DEFAULT 'pending' NOT NULL,
    automatic_done BOOLEAN DEFAULT 0 NOT NULL, attempts JSON DEFAULT '{}' NOT NULL,
    revision INTEGER DEFAULT '0' NOT NULL, primary_genre VARCHAR(100),
    temporary_cover_url TEXT)"""
COLUMNS = (
    "id, artist, title, status, provider, manual, automatic_done, lyrics_status, revision, "
    "primary_genre, checked_at, retry_at, temporary_cover_url, selected, lyrics, "
    "candidates, lyrics_candidates, attempts"
)
INDEXES = {
    "ix_track_metadata_primary_genre": "primary_genre",
    "ix_track_metadata_genre_cover": "id, primary_genre",
    "ix_track_metadata_review_cover": "artist, title, status, lyrics_status, id",
}
# Replaces ix_track_metadata_retry_at, which listed every finished entry (no retry date)
# among those to process.
PENDING = (
    "CREATE INDEX ix_track_metadata_pending ON track_metadata (retry_at, id) "
    "WHERE manual IS 0 AND automatic_done IS 0"
)
# Each is the beginning of a wider index, or serves no query; both cost random page
# writes for every play.
UNUSED = {"ix_plays_track_id": "track_id", "ix_plays_title": "title"}


def rebuild(connection, create, convert):
    connection.exec_driver_sql("DROP TABLE IF EXISTS track_metadata_new")
    connection.exec_driver_sql(create)
    marks = ", ".join("?" * len(COLUMNS.split(", ")))
    last = 0
    while True:
        rows = connection.exec_driver_sql(
            f"SELECT rowid, {COLUMNS} FROM track_metadata WHERE rowid > ? "  # noqa: S608
            "ORDER BY rowid LIMIT 200",
            (last,),
        ).all()
        if not rows:
            break
        last = rows[-1][0]
        connection.exec_driver_sql(
            f"INSERT INTO track_metadata_new ({COLUMNS}) VALUES ({marks})",  # noqa: S608
            [(*row[1:-3], *(convert(value) for value in row[-3:])) for row in rows],
        )
    connection.exec_driver_sql("DROP TABLE track_metadata")
    connection.exec_driver_sql("ALTER TABLE track_metadata_new RENAME TO track_metadata")
    for name, columns in INDEXES.items():
        connection.exec_driver_sql(f"CREATE INDEX {name} ON track_metadata ({columns})")


def upgrade():
    connection = op.get_bind()
    op.create_table(
        "track_totals",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("station_id", sa.Integer, nullable=False),
        sa.Column("track_id", sa.String(64), nullable=True),
        sa.Column("artist", sa.String(300), nullable=True),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("plays", sa.Integer, nullable=False),
        sa.Column("first_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_track_totals_key", "track_totals", ["track_id", "station_id"])
    op.add_column("ranking_states", sa.Column("top", sa.Text, nullable=True))
    op.add_column("ranking_states", sa.Column("top_at", sa.DateTime, nullable=True))
    if connection.dialect.name != "sqlite":
        return
    track_totals.backfill(connection)
    track_totals.install(connection)
    rebuild(connection, NEW, lambda value: pack(unpack(value)))
    connection.exec_driver_sql(PENDING)
    for name in UNUSED:
        connection.exec_driver_sql(f"DROP INDEX IF EXISTS {name}")


def downgrade():
    connection = op.get_bind()
    track_totals.uninstall(connection)
    op.drop_table("track_totals")
    with op.batch_alter_table("ranking_states") as batch:
        batch.drop_column("top_at")
        batch.drop_column("top")
    if connection.dialect.name != "sqlite":
        return
    rebuild(connection, OLD, lambda value: json.dumps(unpack(value)))
    connection.exec_driver_sql(
        "CREATE INDEX ix_track_metadata_retry_at ON track_metadata (retry_at)"
    )
    for name, column in UNUSED.items():
        connection.exec_driver_sql(f"CREATE INDEX IF NOT EXISTS {name} ON plays ({column})")
