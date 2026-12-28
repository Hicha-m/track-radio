"""Administrative reads and station collection controls."""

import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import case, delete, func, or_, select
from sqlalchemy.orm import Session, load_only

from app.admin_sessions import (
    COOKIE,
    current_session,
    establish_session,
    login_budget,
    session_state,
    verify_origin,
)
from app.config import settings
from app.database import get_db
from app.models import GlobalExclusion, MusicReview, Play, Station, TrackMetadata
from app.security import require_admin
from app.services.broadcast_audit import AuditFilters, audit
from app.services.catalog import public_metadata
from app.services.catalog_completion import candidate_completions
from app.services.collection_overview import CollectionFilters
from app.services.data_admin import Correction, apply, play_data, preview
from app.services.exclusions import ExclusionFilters, canonical_exclusions, exclusion_conditions
from app.services.explorer import text_match

router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)])
Db = Annotated[Session, Depends(get_db)]
session_router = APIRouter(prefix="/api/admin")


@router.get("/collection")
def collection(db: Db, filters: Annotated[CollectionFilters, Query()]):
    from app.services.collection_overview import overview

    return overview(db, filters)


class ProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    station_id: int = Field(ge=1, le=2**63 - 1)


@router.post("/collection/probes", status_code=202)
def collection_probes(payload: ProbeRequest, db: Db):
    from app.services.collection_diagnostics import enqueue_probes

    station = db.get(Station, payload.station_id)
    if station is None:
        raise HTTPException(404, "Radio introuvable.")
    return enqueue_probes(db, station)


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: SecretStr = Field(min_length=1, max_length=512)


@session_router.get("/session")
def session(request: Request, db: Db):
    return session_state(current_session(request, db))


@session_router.post("/login")
def login(request: Request, response: Response, payload: Login, db: Db):
    verify_origin(request)
    if request.headers.get("x-admin-login") != "1":
        raise HTTPException(403, "En-tête de connexion requis.")
    expected = settings.admin_token.get_secret_value()
    if not expected:
        raise HTTPException(503, "Administration désactivée côté serveur.")
    login_budget(request)
    if not secrets.compare_digest(payload.token.get_secret_value().encode(), expected.encode()):
        raise HTTPException(401, "Clé administrateur invalide.")
    return establish_session(request, response, db)


@session_router.post("/logout", dependencies=[Depends(require_admin)])
def logout(request: Request, response: Response, db: Db):
    entry = current_session(request, db)
    if entry:
        db.delete(entry)
        db.commit()
    response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")
    return {"authenticated": False}


class StationPreference(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool | None


def station_data(station):
    return {
        "id": station.id,
        "name": station.name,
        "enabled": station.enabled,
        "enabled_override": station.enabled_override,
        "configured": station.configured,
        "config_enabled": station.config_enabled,
    }


@router.get("/access")
def access():
    return {"ok": True}


@router.get("/stations")
def stations(db: Db):
    return [station_data(s) for s in db.scalars(select(Station).order_by(Station.name))]


@router.get("/dashboard")
def dashboard_summary(db: Db, filters: Annotated[ExclusionFilters, Query()]):
    unicode = db.get_bind().dialect.name == "sqlite"
    visible = exclusion_conditions(
        filters.exclusions, unicode, artist=TrackMetadata.artist, title=TrackMetadata.title
    )
    review = or_(
        TrackMetadata.status.in_(["ambiguous", "not_found", "error"]),
        TrackMetadata.lyrics_status.in_(["ambiguous", "not_found", "error"]),
    )
    since = datetime.now(UTC) - timedelta(hours=24)
    recent_plays, last_detection = db.execute(
        select(func.count(Play.id), func.max(Play.detected_at)).where(
            Play.detected_at >= since, *exclusion_conditions(filters.exclusions, unicode)
        )
    ).one()
    visible_tracks, review_tracks = db.execute(
        select(
            func.count(TrackMetadata.id),
            func.count(case((review, TrackMetadata.id))),
        ).where(*visible)
    ).one()
    return {
        "active_stations": db.scalar(
            select(func.count(Station.id)).where(Station.enabled, Station.configured)
        ),
        "visible_tracks": visible_tracks,
        "review_tracks": review_tracks,
        "recent_plays": recent_plays,
        "last_detection": last_detection.replace(tzinfo=UTC) if last_detection else None,
    }


@router.patch("/stations/{station_id}")
def station_preference(station_id: int, payload: StationPreference, db: Db):
    station = db.get(Station, station_id)
    if station is None:
        raise HTTPException(404, "Radio introuvable.")
    if not station.configured and payload.enabled is True:
        raise HTTPException(409, "Cette radio a été retirée de la configuration.")
    station.enabled_override = payload.enabled
    station.enabled = station.configured and (
        payload.enabled if payload.enabled is not None else station.config_enabled
    )
    db.commit()
    return station_data(station)


def admin_metadata(entry, details=True):
    result = {
        **public_metadata(entry),
        "artist": entry.artist,
        "title": entry.title,
        "automatic_done": entry.automatic_done,
    }
    if details:
        result.update(
            revision=entry.revision,
            candidate_completions=candidate_completions(entry),
            candidates=entry.candidates,
            lyrics_candidates=entry.lyrics_candidates,
            lyrics=entry.lyrics,
            attempts=entry.attempts,
        )
    return result


@router.get("/catalog")
def catalogue(
    db: Db,
    q: str = Query("", max_length=200),
    review: bool = False,
    sort: Literal["review", "title", "artist", "recent"] = "review",
    exclusions: str = Query("", max_length=12000),
    page: int = Query(1, ge=1, le=1000000),
):
    recent = (
        select(Play.track_id, func.count().label("plays"))
        .where(Play.detected_at >= datetime.now(UTC) - timedelta(days=7))
        .group_by(Play.track_id)
        .subquery()
    )
    doubtful = case((TrackMetadata.status.in_(["ambiguous", "error"]), 1), else_=0)
    count = func.coalesce(recent.c.plays, 0)
    query = (
        select(TrackMetadata, count)
        .options(
            load_only(
                TrackMetadata.id,
                TrackMetadata.artist,
                TrackMetadata.title,
                TrackMetadata.selected,
                TrackMetadata.status,
                TrackMetadata.manual,
                TrackMetadata.lyrics_status,
                TrackMetadata.primary_genre,
                TrackMetadata.automatic_done,
            )
        )
        .outerjoin(recent, TrackMetadata.id == recent.c.track_id)
    )
    unicode = db.get_bind().dialect.name == "sqlite"
    try:
        exclusions = canonical_exclusions(exclusions)
    except ValueError:
        raise HTTPException(422, "Exclusions invalides.") from None
    query = query.where(
        *exclusion_conditions(
            exclusions, unicode, artist=TrackMetadata.artist, title=TrackMetadata.title
        )
    )
    for word in q.split():
        query = query.where(
            or_(
                text_match(TrackMetadata.artist, word, unicode=unicode),
                text_match(TrackMetadata.title, word, unicode=unicode),
            )
        )
    if review:
        query = query.where(
            or_(
                TrackMetadata.status.in_(["ambiguous", "not_found", "error"]),
                TrackMetadata.lyrics_status.in_(["ambiguous", "not_found", "error"]),
            )
        )
    rows = db.execute(
        query.order_by(
            *{
                "review": [doubtful.desc(), count.desc()],
                "title": [TrackMetadata.title],
                "artist": [TrackMetadata.artist, TrackMetadata.title],
                "recent": [count.desc()],
            }[sort],
            TrackMetadata.id,
        )
        .offset((page - 1) * 25)
        .limit(26)
    ).all()
    return {
        "items": [{**admin_metadata(e, details=False), "recent_plays": n} for e, n in rows[:25]],
        "page": page,
        "has_more": len(rows) > 25,
    }


@router.get("/catalog/{key}")
def catalogue_entry(key: str, db: Db):
    entry = db.get(TrackMetadata, key)
    if entry is None:
        raise HTTPException(404, "Fiche introuvable.")
    return admin_metadata(entry)


class GlobalHiddenTrack(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    artist: str | None = Field(None, max_length=300)
    title: str = Field(min_length=1, max_length=500)


class GlobalHiddenTracks(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[GlobalHiddenTrack] = Field(min_length=1, max_length=50)


@router.post("/exclusions/bulk")
def hide_personal_globally(payload: GlobalHiddenTracks, db: Db):
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    from app.services.exclusions import exclusion_id, global_revision, normalized_pair

    values = {}
    for track in payload.items:
        artist = track.artist or None
        key = exclusion_id(artist, track.title)
        a, t = normalized_pair(artist, track.title)
        values[key] = {
            "id": key,
            "artist": artist,
            "title": track.title,
            "artist_normalized": a,
            "title_normalized": t,
        }
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    db.execute(
        insert(GlobalExclusion)
        .values(list(values.values()))
        .on_conflict_do_nothing(index_elements=[GlobalExclusion.id])
    )
    db.commit()
    return {"revision": global_revision(db), "submitted": len(payload.items)}


@router.get("/exclusions")
def global_exclusions(db: Db):
    from app.services.exclusions import global_revision

    entries = db.scalars(
        select(GlobalExclusion).order_by(GlobalExclusion.title, GlobalExclusion.id)
    )
    return {
        "items": [{"id": t.id, "artist": t.artist, "title": t.title} for t in entries],
        "revision": global_revision(db),
    }


@router.post("/exclusions")
def hide_globally(payload: GlobalHiddenTrack, db: Db):
    from sqlalchemy.exc import IntegrityError

    from app.services.exclusions import exclusion_id, global_revision, normalized_pair

    artist = payload.artist or None
    key = exclusion_id(artist, payload.title)
    if db.get(GlobalExclusion, key) is None:
        a, t = normalized_pair(artist, payload.title)
        db.add(
            GlobalExclusion(
                id=key,
                artist=artist,
                title=payload.title,
                artist_normalized=a,
                title_normalized=t,
            )
        )
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            if db.get(GlobalExclusion, key) is None:
                raise
    return {"id": key, "revision": global_revision(db)}


@router.delete("/exclusions/{key}")
def restore_globally(key: str, db: Db):
    from app.services.exclusions import global_revision

    entry = db.get(GlobalExclusion, key)
    if entry is not None:
        from app.services.music import accept

        # Restoring a title is a decision: the music rules must not reject it again.
        accept(db, entry.artist, entry.title)
        db.execute(delete(GlobalExclusion).where(GlobalExclusion.id == key))
        db.commit()
    return {"revision": global_revision(db)}


class MusicDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    music: bool


@router.get("/music")
def music_reviews(
    db: Db,
    state: Literal["review", "show", "decided"] = "review",
    page: int = Query(1, ge=1, le=100000),
):
    """Lines the music rules doubted or rejected, most recent first."""
    condition = (
        MusicReview.manual.is_(True)
        if state == "decided"
        else (MusicReview.manual.is_(False)) & (MusicReview.kind == state)
    )
    rows = db.execute(
        select(MusicReview, Station.name)
        .outerjoin(Station, Station.id == MusicReview.station_id)
        .where(condition)
        .order_by(MusicReview.last_seen_at.desc(), MusicReview.id)
        .offset((page - 1) * 25)
        .limit(26)
    ).all()
    from app.services.data_admin import utc

    return {
        "items": [
            {
                "id": r.id,
                "artist": r.artist,
                "title": r.title,
                "station": station,
                "kind": r.kind,
                "reason": r.reason,
                "manual": r.manual,
                "last_seen_at": utc(r.last_seen_at),
            }
            for r, station in rows[:25]
        ],
        "total": db.scalar(select(func.count()).select_from(MusicReview).where(condition)),
        "has_more": len(rows) > 25,
    }


@router.post("/music/{key}")
def decide_music(key: str, payload: MusicDecision, db: Db):
    from app.services.exclusions import global_revision
    from app.services.music import decide

    review = db.get(MusicReview, key)
    if review is None:
        raise HTTPException(404, "Titre introuvable.")
    decide(db, review, payload.music)
    return {"id": key, "kind": review.kind, "revision": global_revision(db)}


@router.get("/plays")
def broadcasts(
    db: Db,
    q: str = Query("", max_length=200),
    station_id: int | None = Query(None, ge=1),
    since: datetime | None = None,
    until: datetime | None = None,
    suspicious: bool = False,
    sort: Literal["newest", "oldest", "title", "artist"] = "newest",
    page: int = Query(1, ge=1, le=1000000),
):
    if any(v is not None and v.tzinfo is None for v in (since, until)):
        raise HTTPException(422, "Indiquez un fuseau horaire pour les dates.")
    if since and until and since >= until:
        raise HTTPException(422, "La fin doit être postérieure au début.")
    # Compute proximity before search/date filters, including intervening titles.
    previous = select(
        Play.id.label("play_id"),
        func.lag(Play.detected_at, type_=Play.detected_at.type)
        .over(
            partition_by=(Play.station_id, Play.track_id),
            order_by=(Play.detected_at, Play.id),
        )
        .label("previous_at"),
    ).subquery()
    query = (
        select(Play, Station.name, previous.c.previous_at)
        .join(Station, Station.id == Play.station_id)
        .join(previous, previous.c.play_id == Play.id)
    )
    sqlite = db.get_bind().dialect.name == "sqlite"
    if suspicious:
        seconds = (
            (func.julianday(Play.detected_at) - func.julianday(previous.c.previous_at)) * 86400
            if sqlite
            else func.extract("epoch", Play.detected_at - previous.c.previous_at)
        )
        query = query.where(seconds.between(0, 180.01))
    for word in q.split():
        query = query.where(
            or_(
                text_match(Play.artist, word, unicode=sqlite),
                text_match(Play.title, word, unicode=sqlite),
            )
        )
    if station_id:
        query = query.where(Play.station_id == station_id)
    if since:
        query = query.where(Play.detected_at >= since)
    if until:
        query = query.where(Play.detected_at < until)
    order = {
        "newest": [Play.detected_at.desc(), Play.id.desc()],
        "oldest": [Play.detected_at, Play.id],
        "title": [Play.title, Play.id],
        "artist": [Play.artist, Play.title, Play.id],
    }[sort]
    rows = db.execute(query.order_by(*order).offset((page - 1) * 25).limit(26)).all()
    from app.services.data_admin import utc

    return {
        "items": [
            dict(
                play_data(row),
                station_name=name,
                previous_at=utc(prev).isoformat() if prev else None,
                suspect=prev is not None
                and (utc(row.detected_at) - utc(prev)).total_seconds() <= 180,
            )
            for row, name, prev in rows[:25]
        ],
        "page": page,
        "has_more": len(rows) > 25,
    }


@router.get("/plays/audit")
def audit_broadcasts(db: Db, filters: Annotated[AuditFilters, Query()]):
    return audit(db, filters)


@router.post("/plays/preview")
def preview_broadcasts(payload: Correction, db: Db):
    return preview(db, payload)


class ApplyCorrection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=1, max_length=7000)


@router.post("/plays/apply")
def apply_broadcasts(payload: ApplyCorrection, db: Db):
    return apply(db, payload.token)


@router.get("/workers")
def workers(db: Db, filters: Annotated[ExclusionFilters, Query()]):
    from app.config import settings
    from app.models import ServiceQuota, WorkerEvent, WorkerState, YouTubeMatch
    from app.services.youtube import quota_day

    now = datetime.now(UTC)
    rows = {row.name: row for row in db.scalars(select(WorkerState))}
    items = []
    for name in ("collector", "enrichment", "youtube", "discovery"):
        row = rows.get(name)
        stale_after = max(120, settings.poll_interval_seconds * 3) if name == "collector" else 180
        items.append(
            {
                "name": name,
                "state": "unknown"
                if not row
                else "stale"
                if (now - row.heartbeat_at.replace(tzinfo=UTC)).total_seconds() > stale_after
                else row.state,
                "heartbeat_at": row.heartbeat_at.replace(tzinfo=UTC) if row else None,
                "started_at": row.started_at.replace(tzinfo=UTC) if row else None,
                "completed": row.completed if row else 0,
                "failed": row.failed if row else 0,
                "total": row.total if row else 0,
                "activity": row.activity if row else "",
            }
        )
    quota = db.get(ServiceQuota, "youtube")
    pending = db.scalar(
        select(func.count())
        .select_from(YouTubeMatch)
        .where(
            YouTubeMatch.status.in_(["pending", "error"]),
            *exclusion_conditions(
                filters.exclusions,
                db.get_bind().dialect.name == "sqlite",
                artist=YouTubeMatch.artist,
                title=YouTubeMatch.title,
            ),
        )
    )
    return {
        "items": items,
        "youtube": {
            "configured": bool(settings.youtube_api_key.get_secret_value()),
            "pending": pending,
            "used": quota.used if quota and quota.day == quota_day(now) else 0,
            "limit": settings.youtube_searches_per_day,
            "retry_at": quota.retry_at if quota else None,
            "reset": "America/Los_Angeles",
        },
        "events": [
            {"worker": e.worker, "at": e.at.replace(tzinfo=UTC), "code": e.code}
            for e in db.scalars(select(WorkerEvent).order_by(WorkerEvent.id.desc()).limit(100))
        ],
    }
