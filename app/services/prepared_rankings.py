"""Exact rolling windows, kept up to date off the request path by their changes alone.

Each period is counted once in full. Afterwards every refresh applies only what
changed since the previous one: plays entering and leaving the window, and the
insertions, deletions and corrections journaled by triggers (`ranking_changes`).
A refresh therefore reads a few index pages instead of the whole history, which
matters on a small server where the database does not fit in memory."""

import asyncio
import hashlib
import logging
import time
from collections import Counter, OrderedDict
from datetime import UTC, datetime, timedelta
from threading import Lock
from uuid import uuid4

from sqlalchemy import and_, case, delete, func, insert, literal, select, true, update

from app.models import (
    GlobalExclusion,
    Play,
    RankingChange,
    RankingCount,
    RankingExclusion,
    RankingState,
    Station,
)
from app.services.exclusions import (
    exclusion_conditions,
    global_revision,
    normalized_pair,
    personal_conditions,
    personal_pairs,
)
from app.services.track_identity import identity
from app.services.turns import OneAtATime

PERIODS = {"1": 1, "7": 7, "30": 30, "all": None}
# Seconds between publications. Applying changes costs a few index lookups for any
# period, but each publication makes visitors' reads compute the view again: long
# windows, which barely move in a few minutes, are published less often.
INTERVALS = {"1": 60, "7": 60, "30": 600, "all": 1800}
# Beyond this many changed rows, recount the period instead of applying changes.
REBUILD_ABOVE = 20000
POLL_SECONDS = 5
# Rows per write transaction: the write lock is never held for long on a slow disk.
BATCH = 500
PAUSE_SECONDS = 0.05
logger = logging.getLogger(__name__)


class Inconsistent(Exception):
    """Applying the changes would give a negative count: recount the period."""


def _sqlite(db):
    return db.get_bind().dialect.name == "sqlite"


def _blacklist(db):
    """The global blacklist: {exclusion id: (normalized artist, normalized title)}."""
    rows = db.execute(
        select(
            GlobalExclusion.id, GlobalExclusion.artist_normalized, GlobalExclusion.title_normalized
        )
    )
    return {key: (artist, title) for key, artist, title in rows}


def _revision(blacklist):
    # Same content address as exclusions.global_revision.
    return hashlib.sha256("".join(sorted(blacklist)).encode()).hexdigest()


def _applied(db, period):
    """The blacklist a period's published counts were prepared under."""
    rows = db.execute(
        select(
            RankingExclusion.id,
            RankingExclusion.artist_normalized,
            RankingExclusion.title_normalized,
        ).where(RankingExclusion.period == period)
    )
    return {key: (artist, title) for key, artist, title in rows}


def _visibility(hidden):
    visible = {}

    def check(artist, title):
        # Once per title, with the normalization of the SQL exclusions.
        if (artist, title) not in visible:
            visible[(artist, title)] = normalized_pair(artist, title) not in hidden
        return visible[(artist, title)]

    return check


def _window_counts(db, since, until, visible):
    """A window's counts in the order of ix_ranking_counts_key, station 0 first.

    SQLite groups the window with its external sort; rows then only append to the
    index when written. Core execution streams from the cursor (an ORM session
    would buffer every row)."""
    for station in (literal(0), Play.station_id):
        keys = [Play.track_id, Play.artist, Play.title]
        if station is Play.station_id:
            keys.insert(0, Play.station_id)
        query = select(station, Play.track_id, Play.artist, Play.title, func.count())
        query = query.where(Play.detected_at >= since, Play.detected_at < until)
        for row in db.connection().execute(query.group_by(*keys).order_by(*keys)):
            if visible(row[2], row[3]):
                yield tuple(row)


def _history_counts(db, until, visible):
    """The whole history's counts, one title at a time.

    Plays are read in the order of ix_plays_chart_cover (artist, title): no sort of
    the whole history, whose temporary files re-read the disk many times over when
    the server's memory is smaller than the database."""
    query = (
        select(Play.artist, Play.title, Play.station_id, Play.track_id)
        .where(Play.detected_at < until)
        .order_by(Play.artist, Play.title)
    )
    group, counts = None, Counter()

    def emit():
        artist, title = group
        if not visible(artist, title):
            return
        everywhere = Counter()
        for (station_id, track_id), plays in counts.items():
            everywhere[track_id] += plays
            yield station_id, track_id, artist, title, plays
        for track_id, plays in everywhere.items():
            yield 0, track_id, artist, title, plays

    for artist, title, station_id, track_id in db.connection().execute(query):
        if (artist, title) != group:
            if group is not None:
                yield from emit()
            group, counts = (artist, title), Counter()
        counts[(station_id, track_id)] += 1
    if group is not None:
        yield from emit()


def raw_counts(db, since, until, hidden=None):
    """Exact counts of one window: (station_id, track_id, artist, title, plays)."""
    if hidden is None:
        hidden = set(_blacklist(db).values())
    visible = _visibility(hidden)
    if since is None:
        return _history_counts(db, until, visible)
    return _window_counts(db, since, until, visible)


def journal_position(db):
    return db.scalar(select(func.coalesce(func.max(RankingChange.id), 0)))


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
                    .limit(BATCH)
                )
                started = time.monotonic()
                result = db.execute(delete(RankingCount).where(RankingCount.id.in_(obsolete)))
                db.commit()
                if result.rowcount == 0:
                    break
                time.sleep(max(PAUSE_SECONDS, time.monotonic() - started))


def stale_after(period):
    return max(60, 2 * INTERVALS[period])


def _lock(db):
    # Take the write lock first: what is read next is the latest committed state.
    db.execute(delete(RankingCount).where(RankingCount.id == -1))


def _publish(db, period, cutoff, revision, generation, expected, position, blacklist):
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
    state.generation, state.change_id = generation, position
    _record_blacklist(db, period, blacklist)
    db.commit()
    return True


def _record_blacklist(db, period, blacklist):
    db.execute(delete(RankingExclusion).where(RankingExclusion.period == period))
    if blacklist:
        db.execute(
            insert(RankingExclusion),
            [
                {"period": period, "id": key, "artist_normalized": a, "title_normalized": t}
                for key, (a, t) in blacklist.items()
            ],
        )


def _recount(factory, period, cutoff, generation):
    """Count a whole period again: on first use, after a blacklist change or a gap.

    The new generation is written aside in short batches, then published atomically
    if neither the blacklist nor the published view changed meanwhile."""
    with factory() as source_db:
        _snapshot(source_db)
        # Read in the snapshot of the counts: later changes are applied afterwards.
        blacklist = _blacklist(source_db)
        revision = _revision(blacklist)
        position = journal_position(source_db)
        state = source_db.get(RankingState, period)
        expected = (state.generation, state.calculated_at) if state else None
        days = PERIODS[period]
        since = cutoff - timedelta(days=days) if days else None
        rows = raw_counts(source_db, since, cutoff, set(blacklist.values()))
        batch = []
        for station_id, track_id, artist, title, plays in rows:
            batch.append(
                {
                    "period": period,
                    "generation": generation,
                    "station_id": station_id,
                    "track_id": track_id,
                    "artist": artist,
                    "title": title,
                    "plays": plays,
                }
            )
            if len(batch) == BATCH:
                started = time.monotonic()
                _write(factory, batch)
                batch = []
                # At most half of the disk and of the write lock: recounts are rare
                # and run in the background, visitors and collection come first.
                time.sleep(max(PAUSE_SECONDS, time.monotonic() - started))
        _write(factory, batch)
        source_db.rollback()
    with factory() as writer:
        _lock(writer)
        return _publish(writer, period, cutoff, revision, generation, expected, position, blacklist)


def _write(factory, rows):
    if rows:
        with factory() as writer:
            writer.execute(insert(RankingCount), rows)
            writer.commit()


def _window(period, end):
    days = PERIODS[period]
    return (end - timedelta(days=days) if days else None), end


def _add(deltas, station_id, track_id, artist, title, count):
    deltas[(station_id, track_id, artist, title)] += count
    # The all-stations view moves with every station.
    deltas[(0, track_id, artist, title)] += count


def _journal(db, period, end, after, upto, keep):
    """Journaled changes in (after, upto] of plays dated within the window ending at end."""
    since, until = _window(period, end)
    keys = [RankingChange.station_id, RankingChange.track_id]
    keys += [RankingChange.artist, RankingChange.title]
    query = select(*keys, func.sum(RankingChange.delta)).where(
        RankingChange.id > after, RankingChange.id <= upto, RankingChange.detected_at < until
    )
    if since:
        query = query.where(RankingChange.detected_at >= since)
    for row in db.execute(query.group_by(*keys)):
        if keep(row[2], row[3]):
            yield row


def _changes(db, period, state, cutoff, position, hidden_before, hidden_after):
    """Count differences between the published window and the window ending at cutoff.

    Journaled changes are applied within the old window, under both blacklists (a
    title they disagree on is handled by _hide or _restore); then the window moves
    under the new one: plays now in [old end, cutoff) enter, plays in [old start,
    new start) leave."""
    old = state.calculated_at
    deltas = Counter()
    either = _visibility(hidden_before | hidden_after)
    # Views published before the journal existed (migration 0021) start from its
    # beginning: every change since the migration is in it.
    for row in _journal(db, period, old, state.change_id or 0, position, either):
        _add(deltas, *row)
    play_keys = [Play.station_id, Play.track_id, Play.artist, Play.title]
    visible = _visibility(hidden_after)

    def plays(since, until):
        query = (
            select(*play_keys, func.count())
            .where(Play.detected_at >= since, Play.detected_at < until)
            .group_by(*play_keys)
        )
        return (row for row in db.execute(query) if visible(row[2], row[3]))

    moves = []
    if cutoff > old:
        moves.append((plays(old, cutoff), 1))
        width = _window(period, old)[0]
        if width is not None:
            moves.append((plays(width, _window(period, cutoff)[0]), -1))
    for rows, sign in moves:
        for station_id, track_id, artist, title, count in rows:
            _add(deltas, station_id, track_id, artist, title, sign * count)
            if len(deltas) > 2 * REBUILD_ABOVE:
                return None
    return deltas


def _hidden_keys(db, period, generation, pairs):
    """Ranking keys (track_id, artist, title) of the titles the blacklist now hides.

    Found among the all-stations rows, one per key, outside the write lock: the
    normalization runs once per key."""
    rows = db.execute(
        select(RankingCount.track_id, RankingCount.artist, RankingCount.title).where(
            RankingCount.period == period,
            RankingCount.generation == generation,
            RankingCount.station_id == 0,
        )
    )
    return [tuple(row) for row in rows if normalized_pair(row[1], row[2]) in pairs]


def _hide(db, period, generation, keys, deltas):
    """Remove every published row of these keys, at every station."""
    stations = [0, *db.scalars(select(Station.id))]
    for track_id, artist, title in keys:
        rows = db.execute(
            select(RankingCount.station_id, RankingCount.plays).where(
                RankingCount.period == period,
                RankingCount.generation == generation,
                RankingCount.station_id.in_(stations),
                RankingCount.track_id.is_not_distinct_from(track_id),
                RankingCount.artist.is_not_distinct_from(artist),
                RankingCount.title == title,
            )
        )
        for station_id, plays in rows:
            deltas[(station_id, track_id, artist, title)] -= plays


def _candidates(pair):
    """Identities whose plays can normalize to this blacklist pair.

    Identity and blacklist normalize alike, except that the blacklist turns ’ into '
    and identity collapses spaces: every apostrophe may have been either."""

    def variants(value):
        positions = [i for i, character in enumerate(value) if character == "'"]
        if len(positions) > 6:
            return None
        result = []
        for mask in range(2 ** len(positions)):
            characters = list(value)
            for bit, index in enumerate(positions):
                if mask >> bit & 1:
                    characters[index] = "’"
            result.append("".join(characters))
        return result

    artists, titles = variants(pair[0]), variants(pair[1])
    if artists is None or titles is None:
        return None
    return {identity(artist, title) for artist in artists for title in titles}


def _restored_counts(db, period, end, pairs):
    """Counts of the plays of the titles the blacklist no longer hides, by key."""
    identities = set()
    for pair in pairs:
        found = _candidates(pair)
        if found is None:
            return None
        identities |= found
    since, until = _window(period, end)
    keys = [Play.station_id, Play.track_id, Play.artist, Play.title]
    counts = Counter()
    identities = sorted(identities)
    for start in range(0, len(identities), 500):
        query = (
            select(*keys, func.count())
            .where(Play.track_id.in_(identities[start : start + 500]), Play.detected_at < until)
            .group_by(*keys)
        )
        if since:
            query = query.where(Play.detected_at >= since)
        for station_id, track_id, artist, title, count in db.execute(query):
            if normalized_pair(artist, title) in pairs:
                counts[(station_id, track_id, artist, title)] += count
    return counts


def _lookup(db, period, generation, keys):
    """Published rows of these keys: {key: (row id, plays)}."""
    found = {}
    for key in keys:
        station_id, track_id, artist, title = key
        row = db.execute(
            select(RankingCount.id, RankingCount.plays).where(
                RankingCount.period == period,
                RankingCount.generation == generation,
                RankingCount.station_id == station_id,
                RankingCount.track_id.is_not_distinct_from(track_id),
                RankingCount.artist.is_not_distinct_from(artist),
                RankingCount.title == title,
            )
        ).first()
        if row is not None:
            found[key] = (row.id, row.plays)
    return found


def _plan(period, generation, deltas, rows):
    """Rows to insert, update and delete; refuses changes giving a negative count."""
    inserts, updates, deletes = [], [], []
    for key, delta in deltas.items():
        station_id, track_id, artist, title = key
        row_id, published = rows.get(key, (None, 0))
        plays = published + delta
        if plays < 0:
            raise Inconsistent(period)
        if row_id is None:
            if plays:
                inserts.append(
                    {
                        "period": period,
                        "generation": generation,
                        "station_id": station_id,
                        "track_id": track_id,
                        "artist": artist,
                        "title": title,
                        "plays": plays,
                    }
                )
        elif plays == 0:
            deletes.append(row_id)
        else:
            updates.append({"id": row_id, "plays": plays})
    return inserts, updates, deletes


def _apply(db, inserts, updates, deletes):
    if inserts:
        db.execute(insert(RankingCount), inserts)
    if updates:
        db.execute(update(RankingCount), updates)
    if deletes:
        db.execute(delete(RankingCount).where(RankingCount.id.in_(deletes)))


def _incremental(state, cutoff, sqlite):
    """Whether a period can move forward by its changes alone."""
    if not sqlite or state is None or cutoff < state.calculated_at:
        return False
    days = PERIODS[state.period]
    # Past half a window, recounting reads less than applying the gap.
    return not days or (cutoff - state.calculated_at) * 2 < timedelta(days=days)


def _needs_recount(recount, period, reason):
    # The reason only, never titles: logs may be shared.
    logger.warning("Classement %s à recompter : %s", period, reason)
    recount.append(period)


def _snapshot(db):
    connection = db.connection()
    if connection.dialect.name == "sqlite":
        raw = connection.connection.driver_connection
        if not raw.in_transaction:
            connection.exec_driver_sql("BEGIN")


def _published(state):
    return (state.generation, state.calculated_at, state.change_id, state.exclusion_revision)


def _prepare(factory, periods, cutoff):
    """Everything a pass writes, read in one snapshot without the write lock.

    On a slow disk this takes seconds; the collector, which waits at most 5 s for
    the lock, must not wait for it. Returns (position, revision, blacklist, plans,
    periods to recount)."""
    with factory() as db:
        _snapshot(db)
        position = journal_position(db)
        blacklist = _blacklist(db)
        revision = _revision(blacklist)
        after = set(blacklist.values())
        states = {s.period: s for s in db.scalars(select(RankingState))}
        plans, recount, anonymous = {}, [], None
        for period in periods:
            state = states.get(period)
            if not _incremental(state, cutoff, True):
                _needs_recount(recount, period, "no view or interruption too long")
                continue
            applied = _applied(db, period)
            if _revision(applied) != state.exclusion_revision:
                _needs_recount(recount, period, "blacklist applied to the view unknown")
                continue
            before = set(applied.values())
            deltas = _changes(db, period, state, cutoff, position, before, after)
            if deltas is None:
                _needs_recount(recount, period, "too many changes")
                continue
            if after - before:
                keys = _hidden_keys(db, period, state.generation, after - before)
                _hide(db, period, state.generation, keys, deltas)
            if before - after:
                if anonymous is None:
                    anonymous = db.scalar(select(Play.id).where(Play.track_id.is_(None)).limit(1))
                counts = (
                    None
                    if anonymous is not None
                    else _restored_counts(db, period, state.calculated_at, before - after)
                )
                if counts is None:
                    _needs_recount(recount, period, "restored title with plays without identity")
                    continue
                # Read in the same snapshot as the journal: nothing is counted twice.
                for key, count in counts.items():
                    _add(deltas, *key, count)
            deltas = {key: value for key, value in deltas.items() if value}
            if len(deltas) > REBUILD_ABOVE:
                _needs_recount(recount, period, "too many changes")
                continue
            plans[period] = {
                "state": _published(state),
                "deltas": deltas,
                "rows": _lookup(db, period, state.generation, deltas),
                "blacklist_changed": state.exclusion_revision != revision,
            }
        db.rollback()
    return position, revision, blacklist, plans, recount


def _advance(factory, periods, cutoff):
    """Apply the changes of every period that allows it.

    Reads happen in a snapshot first; the write transaction then only adds the few
    changes journaled meanwhile and writes. Returns the periods that need a full
    recount instead."""
    with factory() as probe:
        if not _sqlite(probe):
            return list(periods)
    position, revision, blacklist, plans, recount = _prepare(factory, periods, cutoff)
    if not plans:
        return recount
    with factory() as db:
        _lock(db)
        try:
            if _revision(_blacklist(db)) != revision:
                db.rollback()  # The blacklist moved since it was read: next pass.
                return recount
            latest = journal_position(db)
            states = {s.period: s for s in db.scalars(select(RankingState))}
            visible = _visibility(set(blacklist.values()))
            for period, plan in plans.items():
                state = states.get(period)
                if state is None or _published(state) != plan["state"]:
                    continue
                deltas = Counter(plan["deltas"])
                # Changes journaled since the snapshot, within the new window.
                for row in _journal(db, period, cutoff, position, latest, visible):
                    _add(deltas, *row)
                deltas = {key: value for key, value in deltas.items() if value}
                rows = dict(plan["rows"])
                missing = [key for key in deltas if key not in plan["deltas"]]
                rows.update(_lookup(db, period, state.generation, missing))
                try:
                    _apply(db, *_plan(period, state.generation, deltas, rows))
                except Inconsistent:
                    _needs_recount(recount, period, "a count would become negative")
                    continue
                state.calculated_at, state.change_id = cutoff, latest
                if plan["blacklist_changed"]:
                    state.exclusion_revision = revision
                    _record_blacklist(db, period, blacklist)
            # Entries every period has applied are no longer needed.
            applied = [s.change_id for s in states.values()]
            if set(states) == set(PERIODS) and None not in applied:
                # A view still without position may need every entry.
                db.execute(delete(RankingChange).where(RankingChange.id <= min(applied)))
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return recount


def refresh(factory, now=None, periods=None, recount_limit=None):
    """Bring the given periods (all by default) up to date at one exact cutoff.

    Periods move forward by their changes; those that cannot (first use, long
    interruption, inconsistency) are recounted, at most `recount_limit` per call.
    Returns every period that needs a recount."""
    cutoff = (now or datetime.now(UTC)).astimezone(UTC).replace(tzinfo=None, microsecond=0)
    selected = list(PERIODS if periods is None else periods)
    recount = _advance(factory, selected, cutoff)
    executed = recount if recount_limit is None else recount[:recount_limit]
    generation = uuid4().hex
    try:
        for period in executed:
            _recount(factory, period, cutoff, generation)
    finally:
        if executed:
            # The replaced generation, or the rows of one that was not published.
            cleanup(factory)
    store_top(factory, [p for p in selected if p not in recount or p in executed])
    return recount


TOP_KEPT = 100


def store_top(factory, periods):
    """Rank once, when a view is published, what every visitor of the home page reads."""
    for period in periods:
        with factory() as db:
            state = _state_key(db, period, None)
            if state is None:
                continue
            rows = _ranked(db, period, TOP_KEPT, "", None, (), False)
            db.rollback()
            # Rows and their state come from one statement: ignored if a newer view exists.
            if not rows or rows[0].generation != state[0]:
                continue
            items = [[r.artist, r.title, r.plays] for r in rows if r.plays is not None]
            db.execute(
                update(RankingState)
                .where(
                    RankingState.period == period,
                    RankingState.generation == rows[0].generation,
                    RankingState.calculated_at == rows[0].calculated_at,
                )
                .values(top=items, top_at=rows[0].calculated_at)
                .execution_options(synchronize_session=False)
            )
            db.commit()


def _stored_top(db, period, state):
    """The stored first titles, only if they belong to exactly this published view."""
    row = db.execute(
        select(RankingState.top, RankingState.top_at).where(
            RankingState.period == period,
            RankingState.generation == state[0],
            RankingState.calculated_at == state[1],
            RankingState.exclusion_revision == state[2],
        )
    ).first()
    return row.top if row and row.top is not None and row.top_at == state[1] else None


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
        # One recount per pass: the other periods keep moving meanwhile.
        refresh(factory, now, periods, recount_limit=1)
    return periods


def _ranked(db, period, limit, exclusions, station_id, station_ids, blacklist):
    """Top rows of the published generation, with the visitor's exclusions applied."""
    model = RankingCount
    sqlite = db.get_bind().dialect.name == "sqlite"
    artist, title = func.min(model.artist).label("artist"), func.min(model.title).label("title")
    total = func.sum(model.plays).label("plays")
    # Whether the title has one spelling only: then hiding it is all or nothing.
    uniform = and_(
        func.min(model.title) == func.max(model.title),
        func.coalesce(func.min(model.artist) == func.max(model.artist), true()),
        func.count(model.artist).in_((0, func.count())),
    ).label("uniform")
    # The blacklist was applied while preparing. Only when it changed since then is it
    # checked again here (one Python function per prepared row), until the preparer,
    # woken by that change, publishes views prepared under the new blacklist.
    hidden = (
        exclusion_conditions(exclusions, sqlite, artist=model.artist, title=model.title)
        if blacklist
        else personal_conditions(exclusions, sqlite, artist=model.artist, title=model.title)
    )
    grouped = (
        select(artist, title, total, uniform)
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
            grouped.c.uniform,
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


def _keep(request, cached):
    with _results_lock:
        _results[request] = cached
        _results.move_to_end(request)
        while len(_results) > RESULTS_KEPT:
            _results.popitem(last=False)


# Titles ranked beyond the requested ones, to replace those a visitor hides.
SPARE = 120


def _personal(db, period, limit, exclusions, station_id, station_ids, state):
    """A visitor's ranking from the one common to a selection of stations, read once.

    None when it cannot be exact: a title hidden under some of its spellings only, or
    too many titles hidden."""
    request = (db.get_bind(), period, TOP_KEPT + SPARE, "common", station_id, tuple(station_ids))
    common = _cached(request, state)
    if common is None:
        with _turn:
            common = _cached(request, state)
            if common is None:
                common = _common(db, request, state)
        if common is None:
            return None
    hidden = personal_pairs(exclusions)
    loose = {_loose(pair) for pair in hidden}
    items = []
    for artist, title, plays, uniform, pair, spelling in common[1]:
        if not uniform and spelling in loose:
            return None
        if pair not in hidden:
            items.append((artist, title, plays))
            if len(items) == limit:
                return tuple(items)
    return tuple(items) if len(common[1]) < TOP_KEPT + SPARE else None


def _common(db, request, state):
    """The first titles for everyone, with what hiding one of them requires."""
    _bind, period, limit, _common, station_id, station_ids = request
    rows = _ranked(db, period, limit, "", station_id, station_ids, False)
    if not rows or (*rows[0][:3], state[3]) != state or global_revision(db) != state[3]:
        return None
    rows = [r for r in rows if r.plays is not None]
    pairs = [normalized_pair(r.artist, r.title) for r in rows]
    items = tuple(
        (r.artist, r.title, r.plays, bool(r.uniform), pair, _loose(pair))
        for r, pair in zip(rows, pairs, strict=True)
    )
    _keep(request, (state, items))
    return state, items


def _loose(pair):
    # The spellings of one identity (track_identity) differ by apostrophes and spaces.
    return tuple(" ".join(value.replace("’", "'").split()) for value in pair)


# The views of the home page are stored when published and never wait here.
_turn = OneAtATime()


def _cached(request, state):
    with _results_lock:
        cached = _results.get(request)
        if cached is None or cached[0] != state:
            return None
        _results.move_to_end(request)
        return cached


def _compute(db, request, state):
    """(state, items) of a view not in memory; None before the first publication."""
    _bind, period, limit, exclusions, station_id, station_ids = request
    revision = state[3]
    if state[2] == revision:
        if exclusions or station_id or station_ids:
            items = _personal(db, period, limit, exclusions, station_id, station_ids, state)
            if items is not None:
                return state, items
        elif limit <= TOP_KEPT:
            top = _stored_top(db, period, state)
            if top is not None and global_revision(db) == revision:
                return state, tuple(tuple(item) for item in top[:limit])
    blacklist = state[2] != revision
    with _turn:
        # Another visitor may have computed it while this one waited.
        if cached := _cached(request, state):
            return cached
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
    return (first.generation, first.calculated_at, first.exclusion_revision, revision), items


def read(db, period, limit, exclusions="", station_id=None, station_ids=(), now=None):
    revision = global_revision(db)
    state = _state_key(db, period, revision)
    if state is None:
        return None
    request = (db.get_bind(), period, limit, exclusions, station_id, tuple(station_ids))
    cached = _cached(request, state)
    if cached is None:
        cached = _compute(db, request, state)
        if cached is None:
            return None
        _keep(request, cached)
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


def _due_now(factory):
    with factory() as db:
        return due(db)


def _recount_now(factory, period):
    cutoff = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    try:
        published = _recount(factory, period, cutoff, uuid4().hex)
        if published:
            store_top(factory, [period])
    finally:
        cleanup(factory)
    logger.info("Classement %s recompté%s", period, "" if published else " (non publié)")


async def loop(factory):
    """Every few seconds, move the due views forward by their changes.

    Recounts and the removal of old rows run in a background task, one at a time:
    on a small server they take many minutes, during which the other views keep
    moving. A view awaiting its recount keeps its published counts."""
    from sqlalchemy.orm import sessionmaker

    from app.database import make_engine

    # Own pools keep the preparer's read snapshot and brief writes away from
    # the collector's two connections.
    with factory() as db:
        ranking_engine = make_engine(db.get_bind().url.render_as_string(hide_password=False))
    ranking_factory = sessionmaker(bind=ranking_engine, expire_on_commit=False)
    pending = set()

    async def background(work, *args):
        try:
            await asyncio.to_thread(work, ranking_factory, *args)
        except Exception as error:
            logger.warning("Tâche de fond des classements interrompue (%s)", type(error).__name__)

    task = asyncio.create_task(background(cleanup))
    while True:
        started = time.monotonic()
        try:
            periods = [p for p in await asyncio.to_thread(_due_now, ranking_factory)]
            active = [p for p in periods if p not in pending]
            if active:
                pending.update(await asyncio.to_thread(refresh, ranking_factory, None, active, 0))
            if pending and task.done():
                period = next(p for p in PERIODS if p in pending)

                async def recount(period=period):
                    try:
                        await background(_recount_now, period)
                    finally:
                        pending.discard(period)

                task = asyncio.create_task(recount())
        except Exception as error:
            logger.warning(
                "Préparation du classement indisponible (%s) ; nouvel essai dans %s s",
                type(error).__name__,
                POLL_SECONDS,
            )
        elapsed = time.monotonic() - started
        if elapsed > 10:
            logger.warning("Actualisation des classements lente : %.0f s", elapsed)
        await asyncio.sleep(POLL_SECONDS)
