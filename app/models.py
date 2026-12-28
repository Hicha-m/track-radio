from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    event,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.services.packed_json import PackedJSON


class Base(DeclarativeBase):
    pass


class GlobalExclusion(Base):
    __tablename__ = "global_exclusions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    artist: Mapped[str | None] = mapped_column(String(300), nullable=True)
    title: Mapped[str] = mapped_column(String(500))
    artist_normalized: Mapped[str] = mapped_column(Text)
    title_normalized: Mapped[str] = mapped_column(Text)
    __table_args__ = (Index("ix_global_exclusions_match", "artist_normalized", "title_normalized"),)


class MusicReview(Base):
    """Lines rejected or doubted by the music rules, and the administrator's decisions."""

    __tablename__ = "music_reviews"
    __table_args__ = (Index("ix_music_reviews_queue", "manual", "kind", "last_seen_at"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    artist: Mapped[str | None] = mapped_column(String(300), nullable=True)
    title: Mapped[str] = mapped_column(String(500))
    station_id: Mapped[int | None] = mapped_column(
        ForeignKey("stations.id", ondelete="SET NULL"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(10))
    reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    manual: Mapped[bool] = mapped_column(Boolean, default=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AdminSession(Base):
    __tablename__ = "admin_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    key_signature: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class TrackMetadata(Base):
    __tablename__ = "track_metadata"
    __table_args__ = (
        Index("ix_track_metadata_genre_cover", "id", "primary_genre").ddl_if(dialect="sqlite"),
        Index(
            "ix_track_metadata_review_cover", "artist", "title", "status", "lyrics_status", "id"
        ).ddl_if(dialect="sqlite"),
        # The enrichment queue: the few entries still to process.
        Index(
            "ix_track_metadata_pending",
            "retry_at",
            "id",
            sqlite_where=text("manual IS 0 AND automatic_done IS 0"),
        ).ddl_if(dialect="sqlite"),
    )
    # Order matters on SQLite: a value placed after long ones is reached only by reading
    # them. State first, then what pages display, then the bulky proposals.
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    artist: Mapped[str | None] = mapped_column(String(300), nullable=True)
    title: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    provider: Mapped[str] = mapped_column(String(20), default="deezer")
    manual: Mapped[bool] = mapped_column(Boolean, default=False)
    automatic_done: Mapped[bool] = mapped_column(Boolean, default=False)
    lyrics_status: Mapped[str] = mapped_column(String(20), default="pending")
    revision: Mapped[int] = mapped_column(Integer, default=0)
    primary_genre: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    temporary_cover_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    selected: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    lyrics: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Loaded together, only when read: administration and enrichment.
    candidates: Mapped[list] = mapped_column(
        PackedJSON, default=list, deferred=True, deferred_group="proposals"
    )
    lyrics_candidates: Mapped[list] = mapped_column(
        PackedJSON, default=list, deferred=True, deferred_group="proposals"
    )
    attempts: Mapped[dict] = mapped_column(
        PackedJSON, default=dict, deferred=True, deferred_group="proposals"
    )


class Station(Base):
    __tablename__ = "stations"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    stream_url: Mapped[str] = mapped_column(Text)
    website_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_type: Mapped[str] = mapped_column(String(20), default="icy")
    metadata_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    json_artist_path: Mapped[str | None] = mapped_column(String(200), nullable=True)
    json_title_path: Mapped[str | None] = mapped_column(String(200), nullable=True)
    json_started_path: Mapped[str | None] = mapped_column(String(200), nullable=True)
    html: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    collection_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    enabled_override: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    config_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    configured: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    plays: Mapped[list["Play"]] = relationship(back_populates="station")


class Play(Base):
    __tablename__ = "plays"
    __table_args__ = (
        Index("ix_plays_station_detected", "station_id", "detected_at"),
        Index("ix_plays_detected", "detected_at"),
        # Keep analytics off the much wider source-payload rows on SQLite.
        Index(
            "ix_plays_chart_cover", "artist", "title", "detected_at", "station_id", "track_id"
        ).ddl_if(dialect="sqlite"),
        Index(
            "ix_plays_period_cover", "detected_at", "artist", "title", "station_id", "track_id"
        ).ddl_if(dialect="sqlite"),
        Index("ix_plays_track_station_detected", "track_id", "station_id", "detected_at"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    track_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    station_id: Mapped[int] = mapped_column(ForeignKey("stations.id", ondelete="CASCADE"))
    artist: Mapped[str | None] = mapped_column(String(300), nullable=True)
    title: Mapped[str] = mapped_column(String(500))
    raw_metadata: Mapped[str] = mapped_column(Text)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source: Mapped[str] = mapped_column(String(20))
    station: Mapped[Station] = relationship(back_populates="plays")


@event.listens_for(Play, "before_insert")
def assign_track_identity(mapper, connection, target):
    from app.services.track_identity import identity

    target.track_id = identity(target.artist, target.title)


class StationArtwork(Base):
    """Official station image found by the worker, read without network on requests."""

    __tablename__ = "station_artwork"
    station_id: Mapped[int] = mapped_column(
        ForeignKey("stations.id", ondelete="CASCADE"), primary_key=True
    )
    site: Mapped[str] = mapped_column(Text)
    image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class YouTubeMatch(Base):
    __tablename__ = "youtube_matches"
    track_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    artist: Mapped[str | None] = mapped_column(String(300), nullable=True)
    title: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    candidates: Mapped[list] = mapped_column(JSON, default=list)
    selected: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    manual: Mapped[bool] = mapped_column(Boolean, default=False)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MediaDiscovery(Base):
    __tablename__ = "media_discovery"
    track_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)


class ServiceQuota(Base):
    __tablename__ = "service_quotas"
    name: Mapped[str] = mapped_column(String(40), primary_key=True)
    day: Mapped[str] = mapped_column(String(10))
    used: Mapped[int] = mapped_column(Integer, default=0)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkerState(Base):
    __tablename__ = "worker_states"
    name: Mapped[str] = mapped_column(String(40), primary_key=True)
    state: Mapped[str] = mapped_column(String(20))
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    activity: Mapped[str] = mapped_column(String(100), default="")


class WorkerEvent(Base):
    __tablename__ = "worker_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    worker: Mapped[str] = mapped_column(String(40))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    code: Mapped[str] = mapped_column(String(40))


class CollectionStatus(Base):
    """Technical counters only: never store track identities or upstream payloads."""

    __tablename__ = "collection_status"
    station_id: Mapped[int] = mapped_column(
        ForeignKey("stations.id", ondelete="CASCADE"), primary_key=True
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_observation_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_change_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    probe_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str] = mapped_column(String(32), default="unknown")
    http_status: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    successes: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[int] = mapped_column(Integer, default=0)
    consecutive_errors: Mapped[int] = mapped_column(Integer, default=0)
    runtime: Mapped[dict] = mapped_column(JSON, default=dict)


class CollectionEvent(Base):
    __tablename__ = "collection_events"
    __table_args__ = (
        Index("ix_collection_station_id", "station_id", "id"),
        Index("ix_collection_started", "started_at"),
        Index("ix_collection_pending", "kind", "outcome", "id"),
        {"sqlite_autoincrement": True},
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    attempt_id: Mapped[str] = mapped_column(String(32), unique=True)
    round_id: Mapped[str | None] = mapped_column(String(32))
    station_id: Mapped[int] = mapped_column(ForeignKey("stations.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16), default="collection")
    source: Mapped[str] = mapped_column(String(24))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str] = mapped_column(String(32))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    http_status: Mapped[int | None] = mapped_column(Integer)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RankingChange(Base):
    """Journal of play changes, written by SQLite triggers, read by the ranking preparer.

    Every insertion, deletion or correction of a play's ranking key is recorded, so
    prepared rankings move forward by the changes alone instead of recounting."""

    __tablename__ = "ranking_changes"
    __table_args__ = {"sqlite_autoincrement": True}
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    station_id: Mapped[int] = mapped_column(Integer)
    track_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    artist: Mapped[str | None] = mapped_column(String(300), nullable=True)
    title: Mapped[str] = mapped_column(String(500))
    delta: Mapped[int] = mapped_column(Integer)


class TrackTotal(Base):
    """Plays of one title on one station, over the whole history (SQLite triggers)."""

    __tablename__ = "track_totals"
    __table_args__ = (Index("ix_track_totals_key", "track_id", "station_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    station_id: Mapped[int] = mapped_column(Integer)
    track_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    artist: Mapped[str | None] = mapped_column(String(300), nullable=True)
    title: Mapped[str] = mapped_column(String(500))
    plays: Mapped[int] = mapped_column(Integer)
    first_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RankingExclusion(Base):
    """Blacklist entries applied to a period's prepared counts.

    Knowing what a view already hides lets a blacklist change be applied to the
    titles it concerns instead of recounting the whole period."""

    __tablename__ = "ranking_exclusions"
    period: Mapped[str] = mapped_column(String(8), primary_key=True)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    artist_normalized: Mapped[str] = mapped_column(Text)
    title_normalized: Mapped[str] = mapped_column(Text)


class RankingState(Base):
    __tablename__ = "ranking_states"
    period: Mapped[str] = mapped_column(String(8), primary_key=True)
    calculated_at: Mapped[datetime] = mapped_column(DateTime)
    exclusion_revision: Mapped[str] = mapped_column(String(64))
    generation: Mapped[str] = mapped_column(String(32))
    # Last journal entry already applied; None forces a full recount.
    change_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # First titles of the all-stations view published at top_at: the page most visited
    # reads one row instead of ranking the whole period.
    top: Mapped[list | None] = mapped_column(PackedJSON, nullable=True, deferred=True)
    top_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class RankingCount(Base):
    __tablename__ = "ranking_counts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    period: Mapped[str] = mapped_column(String(8))
    generation: Mapped[str] = mapped_column(String(32), index=True)
    __table_args__ = (
        # One entry per ranking key: the preparer finds changed counts by key and
        # the reader never visits the table (plays is included).
        Index(
            "ix_ranking_counts_key",
            "period",
            "generation",
            "station_id",
            "track_id",
            "artist",
            "title",
            "plays",
        ),
    )
    station_id: Mapped[int] = mapped_column(Integer)
    track_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    artist: Mapped[str | None] = mapped_column(String(300), nullable=True)
    title: Mapped[str] = mapped_column(String(500))
    plays: Mapped[int] = mapped_column(Integer)


@event.listens_for(Base.metadata, "after_create")
def initialize_ranking_changes(metadata, connection, **kw):
    from app.services import ranking_changes, track_totals

    ranking_changes.install(connection)
    track_totals.install(connection)
