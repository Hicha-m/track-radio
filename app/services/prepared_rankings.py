"""Exact rolling windows, updated off the request path, with visibility checked at read."""

import asyncio
import logging
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from threading import Lock
from uuid import uuid4

from sqlalchemy import (
    Column,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    and_,
    case,
    delete,
    func,
    insert,
    literal,
    or_,
    select,
    true,
    union_all,
    update,
)

from app.models import Play, PlayCount, RankingCount, RankingState
from app.services.exclusions import exclusion_conditions, global_revision, personal_conditions

PERIODS = {"1": 1, "7": 7, "30": 30, "all": None}
# Seconds between refreshes: long windows barely move between two passes, and each
# pass stages every count of its window (the 7-day default view: about 150 000 rows).
INTERVALS = {"1": 60, "7": 300, "30": 900, "all": 1800}
# Beyond this many changed rows, build a new generation instead of one long write.
REBUILD_ABOVE = 20000
POLL_SECONDS = 5
KEYS = ("station_id", "track_id", "artist", "title")
FRESH = Table(
    "ranking_fresh",
    MetaData(),
    Column("station_id", Integer),
    Column("track_id", String(64)),
    Column("artist", String(300)),
    Column("title", String(500)),
    Column("plays", Integer),
    Index("ix_ranking_fresh_key", "station_id", "track_id", "artist", "title"),
    prefixes=["TEMPORARY"],
)
logger = logging.getLogger(__name__)


def raw_counts(db, since, until):
    end_hour = until.replace(minute=0, second=0, microsecond=0)
    start_hour = since.replace(minute=0, second=0, microsecond=0) if since else None
    first_full = (
        start_hour + timedelta(hours=1) if start_hour and start_hour != since else start_hour
    )
    columns = ("station_id", "track_id", "artist", "title")
    counter = select(*(getattr(PlayCount, c) for c in columns), PlayCount.plays).where(
        PlayCount.hour < end_hour,
        *exclusion_conditions("", True, artist=PlayCount.artist, title=PlayCount.title),
    )
    if first_full:
        counter = counter.where(PlayCount.hour >= first_full)
    raw = select(*(getattr(Play, c) for c in columns), func.count().label("plays")).where(
        Play.detected_at < until,
        *exclusion_conditions("", db.get_bind().dialect.name == "sqlite"),
    )
    if since:
        raw = raw.where(Play.detected_at >= since)
    if db.get_bind().dialect.name == "sqlite":
        edges = [Play.detected_at >= end_hour]
        if first_full:
            edges.append(Play.detected_at < first_full)
        raw = raw.where(or_(*edges))
        return union_all(counter, raw.group_by(*(getattr(Play, c) for c in columns))).subquery()
    return raw.group_by(*(getattr(Play, c) for c in columns)).subquery()


def cleanup(factory):
    """Delete rows no published state uses, one (period, generation) at a time."""
    with factory() as db:
        published = set(db.execute(select(RankingState.period, RankingState.generation)).all())
        pairs = db.execute(select(RankingCount.period, RankingCount.generation).distinct()).all()
        db.rollback()
        for period, generation in set(pairs) - published:
            while True:
                obsolete = (
                    select(RankingCount.id)
                    .where(RankingCount.period == period, RankingCount.generation == generation)
                    .limit(5000)
                )
                result = db.execute(delete(RankingCount).where(RankingCount.id.in_(obsolete)))
                db.commit()
                if result.rowcount == 0:
                    break


def stale_after(period):
    return max(60, 2 * INTERVALS[period])


def _stage(db, period, cutoff):
    """Fill the temporary table with the exact counts of one window, totals included."""
    FRESH.drop(db.connection(), checkfirst=True)
    FRESH.create(db.connection())
    days = PERIODS[period]
    source = raw_counts(db, cutoff - timedelta(days=days) if days else None, cutoff)
    keys = [source.c[k] for k in KEYS]
    db.execute(
        insert(FRESH).from_select(
            [*KEYS, "plays"], select(*keys, func.sum(source.c.plays)).group_by(*keys)
        )
    )
    # The all-stations view, prepared so the common read need not regroup stations.
    db.execute(
        insert(FRESH).from_select(
            [*KEYS, "plays"],
            select(
                literal(0), FRESH.c.track_id, FRESH.c.artist, FRESH.c.title, func.sum(FRESH.c.plays)
            )
            .where(FRESH.c.station_id != 0)
            .group_by(FRESH.c.track_id, FRESH.c.artist, FRESH.c.title),
        )
    )


def _diff(db, period, generation):
    """Changes from the published rows to the staged counts, by ranking row id."""
    published = (RankingCount.period == period) & (RankingCount.generation == generation)
    same = and_(
        RankingCount.station_id == FRESH.c.station_id,
        RankingCount.track_id.is_not_distinct_from(FRESH.c.track_id),
        RankingCount.artist.is_not_distinct_from(FRESH.c.artist),
        RankingCount.title == FRESH.c.title,
    )
    queries = (
        select(RankingCount.id, FRESH.c.plays)
        .join(FRESH, same)
        .where(published, RankingCount.plays != FRESH.c.plays),
        select(RankingCount.id).where(published, ~select(FRESH.c.plays).where(same).exists()),
        select(FRESH).where(~select(RankingCount.id).where(published, same).exists()),
    )
    changes, budget = [], REBUILD_ABOVE + 1
    # Read at most the rebuild threshold: a larger difference is never held in memory.
    for query in queries:
        rows = db.execute(query).mappings().fetchmany(budget)
        budget -= len(rows)
        changes.append(rows)
        if budget <= 0:
            return None
    return changes


def _lock(db):
    # Take the write lock before checking what was read in the snapshot.
    db.execute(delete(RankingCount).where(RankingCount.id == -1))


def _publish(db, period, cutoff, revision, generation, expected):
    """Within the write transaction: refuse if the blacklist or the published set moved."""
    state = db.get(RankingState, period)
    current = (state.generation, state.calculated_at) if state else None
    if global_revision(db) != revision or current != expected:
        db.rollback()
        return False
    if state is None:
        state = RankingState(period=period)
        db.add(state)
    state.calculated_at, state.exclusion_revision = cutoff, revision
    state.generation = generation
    db.commit()
    return True


def _refresh_period(factory, period, cutoff, generation):
    """Apply a small difference in one transaction, or build a new generation aside.

    Returns True when rows of a new generation were written."""
    with factory() as source_db:
        connection = source_db.connection()
        if connection.dialect.name == "sqlite":
            raw = connection.connection.driver_connection
            if not raw.in_transaction:
                connection.exec_driver_sql("BEGIN")
        try:
            revision = global_revision(source_db)
            state = source_db.get(RankingState, period)
            expected = (state.generation, state.calculated_at) if state else None
            _stage(source_db, period, cutoff)
            changes = state and _diff(source_db, period, state.generation)
            if changes is not None:
                changed, gone, added = changes
                gone = [row["id"] for row in gone]
                with factory() as writer:
                    _lock(writer)
                    if changed:
                        writer.execute(update(RankingCount), [dict(row) for row in changed])
                    for start in range(0, len(gone), 500):
                        writer.execute(
                            delete(RankingCount).where(
                                RankingCount.id.in_(gone[start : start + 500])
                            )
                        )
                    if added:
                        writer.execute(
                            insert(RankingCount),
                            [
                                {**row, "period": period, "generation": state.generation}
                                for row in added
                            ],
                        )
                    _publish(writer, period, cutoff, revision, state.generation, expected)
                return False
            rows = source_db.execute(select(FRESH)).mappings()
            while batch := rows.fetchmany(2000):
                with factory() as writer:
                    writer.execute(
                        insert(RankingCount),
                        [{**row, "period": period, "generation": generation} for row in batch],
                    )
                    writer.commit()
            with factory() as writer:
                _lock(writer)
                _publish(writer, period, cutoff, revision, generation, expected)
            return True
        finally:
            FRESH.drop(source_db.connection(), checkfirst=True)


def refresh(factory, now=None, periods=None):
    """Bring the given periods (all by default) up to date at one exact cutoff.

    Usually only counts that changed are written; the published views stay
    consistent because each period's changes and its state commit together."""
    cutoff = (now or datetime.now(UTC)).astimezone(UTC).replace(tzinfo=None, microsecond=0)
    generation = uuid4().hex
    built = False
    try:
        for period in PERIODS if periods is None else periods:
            built = _refresh_period(factory, period, cutoff, generation) or built
    except BaseException:
        built = True  # Remove rows of an unpublished generation.
        raise
    finally:
        if built:
            cleanup(factory)


def due(db, now=None):
    """Periods whose cadence elapsed, plus every period after a blacklist change."""
    now = (now or datetime.now(UTC)).astimezone(UTC).replace(tzinfo=None)
    revision = global_revision(db)
    states = {s.period: s for s in db.scalars(select(RankingState))}
    db.rollback()
    return [
        period
        for period in PERIODS
        if (state := states.get(period)) is None
        or state.exclusion_revision != revision
        or (now - state.calculated_at).total_seconds() >= INTERVALS[period]
    ]


def refresh_due(factory, now=None):
    with factory() as db:
        periods = due(db, now)
    if periods:
        refresh(factory, now, periods)
    return periods


def _ranked(db, period, limit, exclusions, station_id, station_ids, blacklist):
    """Top rows of the published generation, with the visitor's exclusions applied."""
    model = RankingCount
    sqlite = db.get_bind().dialect.name == "sqlite"
    artist, title = func.min(model.artist).label("artist"), func.min(model.title).label("title")
    total = func.sum(model.plays).label("plays")
    # The blacklist was applied while preparing. Only when it changed since then is it
    # checked again here (one Python function per prepared row), until the preparer,
    # woken by that change, publishes views prepared under the new blacklist.
    hidden = (
        exclusion_conditions(exclusions, sqlite, artist=model.artist, title=model.title)
        if blacklist
        else personal_conditions(exclusions, sqlite, artist=model.artist, title=model.title)
    )
    grouped = (
        select(artist, title, total)
        .join(
            RankingState,
            (model.period == RankingState.period) & (model.generation == RankingState.generation),
        )
        .where(model.period == period, *hidden)
    )
    if not station_id and not station_ids:
        grouped = grouped.where(model.station_id == 0)
    if station_id:
        grouped = grouped.where(model.station_id == station_id)
    if station_ids:
        grouped = grouped.where(model.station_id.in_(station_ids))
    grouped = (
        grouped.group_by(
            case((model.track_id.is_(None), model.artist)),
            case((model.track_id.is_(None), model.title)),
            model.track_id,
        )
        .order_by(total.desc(), title, artist, model.track_id)
        .limit(limit)
        .subquery()
    )
    # One statement: the state and the rows it describes come from the same snapshot.
    return db.execute(
        select(
            RankingState.generation,
            RankingState.calculated_at,
            RankingState.exclusion_revision,
            grouped.c.artist,
            grouped.c.title,
            grouped.c.plays,
        )
        .select_from(RankingState)
        .outerjoin(grouped, true())
        .where(RankingState.period == period)
    ).all()


# Published views change only when the preparer publishes (every 30 s at most): every
# visitor polling the same view reuses one result until then.
_results = OrderedDict()
_results_lock = Lock()
RESULTS_KEPT = 256


def _state_key(db, period, revision):
    state = db.execute(
        select(
            RankingState.generation, RankingState.calculated_at, RankingState.exclusion_revision
        ).where(RankingState.period == period)
    ).first()
    return None if state is None else (*state, revision)


def read(db, period, limit, exclusions="", station_id=None, station_ids=(), now=None):
    revision = global_revision(db)
    state = _state_key(db, period, revision)
    if state is None:
        return None
    request = (db.get_bind(), period, limit, exclusions, station_id, tuple(station_ids))
    with _results_lock:
        cached = _results.get(request)
        if cached and cached[0] == state:
            _results.move_to_end(request)
    if not cached or cached[0] != state:
        blacklist = state[2] != revision
        rows = _ranked(db, period, limit, exclusions, station_id, station_ids, blacklist)
        if not rows:
            return None
        first = rows[0]
        current = global_revision(db)
        if not blacklist and (first.exclusion_revision != current or revision != current):
            # The blacklist changed meanwhile: never show a title it now hides.
            rows = _ranked(db, period, limit, exclusions, station_id, station_ids, True)
            if not rows:
                return None
            first, revision = rows[0], current
        items = tuple((r.artist, r.title, r.plays) for r in rows if r.plays is not None)
        state = (first.generation, first.calculated_at, first.exclusion_revision, revision)
        cached = (state, items)
        with _results_lock:
            _results[request] = cached
            _results.move_to_end(request)
            while len(_results) > RESULTS_KEPT:
                _results.popitem(last=False)
    (_generation, calculated_at, prepared_under, current), items = cached
    cutoff = calculated_at.replace(tzinfo=UTC)
    days = PERIODS[period]
    age = ((now or datetime.now(UTC)) - cutoff).total_seconds()
    return {
        "calculated_at": cutoff,
        "since": cutoff - timedelta(days=days) if days else None,
        "until": cutoff,
        # Views awaiting preparation under a new blacklist are complete for hiding
        # but may still miss a title just restored: they are announced as pending.
        "stale": age > stale_after(period) or prepared_under != current,
        # A title just restored to the blacklist's visible set appears with the next
        # publication, which the change has already triggered: ask again shortly.
        "pending": prepared_under != current,
        "stale_after": stale_after(period),
        "items": [{"artist": a, "title": t, "plays": n} for a, t, n in items],
    }


async def loop(factory):
    from sqlalchemy.orm import sessionmaker

    from app.database import make_engine

    # Own pools keep the preparer's read snapshot and brief writes away from
    # the collector's two connections.
    with factory() as db:
        ranking_engine = make_engine(db.get_bind().url.render_as_string(hide_password=False))
    ranking_factory = sessionmaker(bind=ranking_engine, expire_on_commit=False)
    try:
        await asyncio.to_thread(cleanup, ranking_factory)
    except Exception:
        logger.warning("Nettoyage des classements préparés indisponible")
    while True:
        try:
            await asyncio.to_thread(refresh_due, ranking_factory)
        except Exception:
            logger.warning(
                "Préparation du classement indisponible ; nouvel essai dans %s s", POLL_SECONDS
            )
        await asyncio.sleep(POLL_SECONDS)
