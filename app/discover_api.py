"""What moved, what is new, and where a song plays: reads of the collected plays only."""

import json
import logging
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from threading import Lock, Thread
from time import monotonic
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_heavy_db, heavy_sessions
from app.models import Play, Station
from app.services.catalog import attach_metadata
from app.services.exclusions import ExclusionFilters, exclusion_conditions, global_revision
from app.services.station_selection import station_ids as parse_stations
from app.services.track_identity import identity

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/discover")
Db = Annotated[Session, Depends(get_heavy_db)]
PERIODS = {"1": 1, "7": 7, "30": 30}
RANKS_KEPT = 200
# A song is new when its first play ever is this recent...
NEW_DAYS = 14
# ...which means nothing until the collection itself is clearly older.
HISTORY_DAYS = 21
TRACK_ID = r"^[a-f0-9]{64}$"
StationId = Annotated[int, Field(ge=1, le=2**63 - 1)]

# An expired answer is still served while a new one is computed, up to this age.
STALE_SECONDS = 6 * 3600

_cache = OrderedDict()
_refreshing = set()
_lock = Lock()


def keep(key, seconds, result, stale=STALE_SECONDS):
    now = monotonic()
    with _lock:
        _cache[key] = (now + seconds, now + seconds + stale, result)
        _cache.move_to_end(key)
        while len(_cache) > 128:
            _cache.popitem(last=False)


def refresh(key, seconds, compute):
    try:
        with heavy_sessions()() as db:
            db.info["deadline"] = monotonic() + 3 * settings.sql_heavy_seconds
            keep(key, seconds, compute(db))
    except SQLAlchemyError:
        # The previous answer stays; the next visit tries again.
        logger.warning("discover refresh failed: %s", key[2])
    finally:
        with _lock:
            _refreshing.discard(key)


def remembered(db, name, parameters, seconds, compute, stale=STALE_SECONDS):
    """One result per blacklist revision and parameters: only the first visit waits."""
    key = (db.get_bind(), global_revision(db), name, parameters)
    with _lock:
        fresh, usable, result = _cache.get(key, (0, 0, None))
        now = monotonic()
        late = fresh <= now < usable and key not in _refreshing
        if late:
            _refreshing.add(key)
        if now < usable:
            _cache.move_to_end(key)
    if late:
        Thread(target=refresh, args=(key, seconds, compute), daemon=True).start()
    if now < usable:
        return result
    result = compute(db)
    keep(key, seconds, result, stale)
    return result


def utcnow():
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def visible(db, exclusions):
    """Personal and global exclusions together, before any count."""
    hidden = [identity(t["artist"], t["title"]) for t in json.loads(exclusions or "[]")]
    return [
        Play.track_id.is_not(None),
        *([Play.track_id.not_in(hidden)] if hidden else []),
        *exclusion_conditions(exclusions, db.get_bind().dialect.name == "sqlite"),
    ]


def ranked(db, exclusions, since, until, stations=(), limit=RANKS_KEPT):
    """[(track, artist, title, plays, stations)], most played first."""
    plays = func.count(Play.id)
    title = func.min(Play.title)
    query = select(
        Play.track_id,
        func.min(Play.artist),
        title,
        plays,
        func.count(func.distinct(Play.station_id)),
    ).where(Play.detected_at >= since, Play.detected_at < until, *visible(db, exclusions))
    if len(stations) == 1:
        query = query.where(Play.station_id == stations[0])
    elif stations:
        # The expression keeps SQLite on the covering index of the period: through the
        # stations' index, every play is one random read of a slow disk.
        query = query.where((Play.station_id + 0).in_(stations))
    query = query.group_by(Play.track_id).order_by(plays.desc(), title, Play.track_id)
    return [tuple(row) for row in db.execute(query.limit(limit))]


def described(db, rows):
    return attach_metadata(
        db,
        [
            {"track_id": key, "artist": artist, "title": title, "plays": plays, "stations": radios}
            for key, artist, title, plays, radios in rows
        ],
    )


def main_stations(db):
    """Skyrock broadcasts the same songs on its local antennas: it counts once here."""
    return tuple(
        db.scalars(
            select(Station.id).where(Station.slug.not_like("skyrock-%")).order_by(Station.id)
        )
    )


class MovementFilters(ExclusionFilters):
    period: Literal["1", "7", "30"] = "7"
    station_ids: str = Field("", max_length=2000)


@router.get("/movement")
def movement(db: Db, filters: Annotated[MovementFilters, Query()]):
    """Ranks of the period before the displayed one: {track: rank}."""
    try:
        stations = parse_stations(filters.station_ids)
    except ValueError as error:
        raise HTTPException(422, "Sélection de radios invalide.") from error

    def compute(db):
        width = timedelta(days=PERIODS[filters.period])
        until = utcnow() - width
        rows = ranked(db, filters.exclusions, until - width, until, stations)
        return {
            "ranks": {row[0]: rank for rank, row in enumerate(rows, 1)},
            # Below the last rank kept, a song is not new: only its old rank is unknown.
            "kept": RANKS_KEPT if len(rows) == RANKS_KEPT else None,
        }

    return remembered(db, "movement", (filters.period, stations, filters.exclusions), 1800, compute)


@router.get("/home")
def home(db: Db, filters: Annotated[ExclusionFilters, Query()]):
    """Songs climbing this week, and songs heard for the first time."""

    def compute(db):
        now, week = utcnow(), timedelta(days=7)
        stations = main_stations(db)
        if not stations:
            return {"rising": [], "fresh": []}
        current = ranked(db, filters.exclusions, now - week, now, stations)
        before = {
            row[0]: rank
            for rank, row in enumerate(
                ranked(db, filters.exclusions, now - 2 * week, now - week, stations), 1
            )
        }
        climbs = [
            (before[row[0]] - rank, before[row[0]], rank, row)
            for rank, row in enumerate(current[:60], 1)
            if before.get(row[0], 0) - rank >= 3
        ]
        climbs = sorted(climbs, key=lambda climb: (-climb[0], climb[2]))[:12]
        rising = described(db, [climb[3] for climb in climbs])
        for item, (places, previous, rank, _) in zip(rising, climbs, strict=True):
            item.update(places=places, previous=previous, rank=rank)
        return {"rising": rising, "fresh": first_heard(db, current, now)}

    return remembered(db, "home", filters.exclusions, 600, compute)


def first_heard(db, rows, now):
    oldest = db.scalar(select(func.min(Play.detected_at)))
    if oldest is None or oldest > now - timedelta(days=HISTORY_DAYS):
        return []
    keys = [row[0] for row in rows]
    first = dict(
        db.execute(
            select(Play.track_id, func.min(Play.detected_at))
            .where(Play.track_id.in_(keys))
            .group_by(Play.track_id)
        ).all()
    )
    recent = [row for row in rows if first[row[0]] >= now - timedelta(days=NEW_DAYS)][:12]
    items = described(db, recent)
    for item in items:
        item["first_at"] = first[item["track_id"]].replace(tzinfo=UTC)
    return items


class LastFilters(ExclusionFilters):
    tracks: str = Field(max_length=65 * 60, pattern=r"^[a-f0-9]{64}(,[a-f0-9]{64}){0,59}$")


@router.get("/last")
def last_plays(db: Db, filters: Annotated[LastFilters, Query()]):
    """The latest play of each of these songs, for the favourites kept in the browser."""

    def compute(db):
        items = {}
        for key in dict.fromkeys(filters.tracks.split(",")):
            row = db.execute(
                select(Play.detected_at, Play.station_id, Station.name)
                .join(Station)
                .where(Play.track_id == key, *visible(db, filters.exclusions))
                .order_by(Play.detected_at.desc())
                .limit(1)
            ).first()
            if row:
                items[key] = {
                    "detected_at": row[0].replace(tzinfo=UTC),
                    "station_id": row[1],
                    "station_name": row[2],
                }
        return {"items": items}

    return remembered(db, "last", (filters.tracks, filters.exclusions), 30, compute, stale=0)


class TrackFilters(ExclusionFilters):
    track_id: str = Field(pattern=TRACK_ID)


@router.get("/track")
def track(db: Db, filters: Annotated[TrackFilters, Query()]):
    """Plays per UTC day over two weeks, and the stations that play it most in seven days."""

    def compute(db):
        now = utcnow()
        first = (now - timedelta(days=13)).replace(hour=0, minute=0, second=0)
        where = [Play.track_id == filters.track_id, *visible(db, filters.exclusions)]
        day = func.date(Play.detected_at)
        counts = {
            str(key): plays
            for key, plays in db.execute(
                select(day, func.count()).where(*where, Play.detected_at >= first).group_by(day)
            )
        }
        days = [(first + timedelta(days=i)).date().isoformat() for i in range(14)]
        stations = db.execute(
            select(Station.id, Station.name, func.count().label("plays"))
            .select_from(Play)
            .join(Station)
            .where(*where, Play.detected_at >= now - timedelta(days=7))
            .group_by(Station.id, Station.name)
            .order_by(func.count().desc(), Station.name)
        ).all()
        return {
            "days": [{"day": key, "plays": counts.get(key, 0)} for key in days],
            "stations": [{"id": i, "name": n, "plays": p} for i, n, p in stations],
        }

    return remembered(db, "track", (filters.track_id, filters.exclusions), 60, compute, stale=0)


class StationFilters(ExclusionFilters):
    station_id: StationId


@router.get("/station")
def station(db: Db, filters: Annotated[StationFilters, Query()]):
    """A station's last seven days."""
    if db.get(Station, filters.station_id) is None:
        raise HTTPException(404, "Radio introuvable.")

    def compute(db):
        now = utcnow()
        since = now - timedelta(days=7)
        plays, unique = db.execute(
            select(func.count(), func.count(func.distinct(Play.track_id))).where(
                Play.station_id == filters.station_id,
                Play.detected_at >= since,
                *visible(db, filters.exclusions),
            )
        ).one()
        top = ranked(db, filters.exclusions, since, now, (filters.station_id,), 10)
        return {"plays": plays, "unique_tracks": unique, "top": described(db, top)}

    return remembered(db, "station", (filters.station_id, filters.exclusions), 300, compute)


class CompareFilters(ExclusionFilters):
    station_a: StationId
    station_b: StationId


@router.get("/compare")
def compare(db: Db, filters: Annotated[CompareFilters, Query()]):
    """The songs two stations share in seven days, and each one's own."""
    if filters.station_a == filters.station_b:
        raise HTTPException(422, "Choisissez deux radios différentes.")
    pair = (filters.station_a, filters.station_b)

    def compute(db):
        now = utcnow()
        since = now - timedelta(days=7)
        sides = [
            {row[0]: row for row in ranked(db, filters.exclusions, since, now, (s,), 5000)}
            for s in pair
        ]
        common = [
            (*sides[0][key][:3], sides[0][key][3] + sides[1][key][3], 2)
            for key in sides[0].keys() & sides[1].keys()
        ]
        common = sorted(common, key=lambda row: (-row[3], row[2], row[0]))
        items = described(db, common[:20])
        for item in items:
            item["plays_a"] = sides[0][item["track_id"]][3]
            item["plays_b"] = sides[1][item["track_id"]][3]
        own = [
            described(db, [r for key, r in side.items() if key not in other][:10])
            for side, other in (sides, sides[::-1])
        ]
        return {
            "shared": len(common),
            "total_a": len(sides[0]),
            "total_b": len(sides[1]),
            "common": items,
            "only_a": own[0],
            "only_b": own[1],
        }

    return remembered(db, "compare", (*pair, filters.exclusions), 300, compute)
