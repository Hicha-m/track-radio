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

from sqlalchemy import case, delete, func, insert, literal, select, true, update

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
)
from app.services.track_identity import identity

PERIODS = {"1": 1, "7": 7, "30": 30, "all": None}
# Seconds between refreshes. Applying a minute of changes costs a few index lookups
# for any period, so every view follows the same cadence.
INTERVALS = {period: 60 for period in PERIODS}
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
                result = db.execute(delete(RankingCount).where(RankingCount.id.in_(obsolete)))
                db.commit()
                if result.rowcount == 0:
                    break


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
        connection = source_db.connection()
        if connection.dialect.name == "sqlite":
            raw = connection.connection.driver_connection
            if not raw.in_transaction:
                connection.exec_driver_sql("BEGIN")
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
                _write(factory, batch)
                batch = []
                # Leave the disk to visitors between batches: recounts are rare.
                time.sleep(PAUSE_SECONDS)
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


def _blacklist_changes(factory, periods):
    """What a blacklist change needs, read before taking the write lock.

    Returns {period: {"hidden": (pairs, keys), "restored": (pairs, position, counts)}};
    counts is None when the plays of a title cannot all be found by identity (plays
    recorded without one)."""
    with factory() as db:
        connection = db.connection()
        if connection.dialect.name == "sqlite":
            raw = connection.connection.driver_connection
            if not raw.in_transaction:
                connection.exec_driver_sql("BEGIN")
        position = journal_position(db)
        blacklist = _blacklist(db)
        current, revision = set(blacklist.values()), _revision(blacklist)
        states = {s.period: s for s in db.scalars(select(RankingState))}
        anonymous = None
        result = {}
        for period in periods:
            state = states.get(period)
            if state is None or state.exclusion_revision == revision:
                continue
            applied = set(_applied(db, period).values())
            work = {}
            hidden = frozenset(current - applied)
            if hidden:
                work["hidden"] = (hidden, _hidden_keys(db, period, state.generation, hidden))
            restored = frozenset(applied - current)
            if restored:
                if anonymous is None:
                    anonymous = db.scalar(select(Play.id).where(Play.track_id.is_(None)).limit(1))
                counts = (
                    None
                    if anonymous is not None
                    else _restored_counts(db, period, state.calculated_at, restored)
                )
                work["restored"] = (restored, position, counts)
            result[period] = work
        db.rollback()
        return result


def _plan(db, period, generation, deltas):
    """Rows to insert, update and delete; refuses changes giving a negative count."""
    inserts, updates, deletes = [], [], []
    for (station_id, track_id, artist, title), delta in deltas.items():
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
        plays = (row.plays if row else 0) + delta
        if plays < 0:
            raise Inconsistent(period)
        if row is None:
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
            deletes.append(row.id)
        else:
            updates.append({"id": row.id, "plays": plays})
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


def _advance(factory, periods, cutoff):
    """Apply the changes of every period that allows it, in one short transaction.

    A blacklist change is applied to the titles it concerns. Returns the periods
    that need a full recount instead."""
    with factory() as probe:
        if not _sqlite(probe):
            return list(periods)
    prepared = _blacklist_changes(factory, periods)
    with factory() as db:
        _lock(db)
        blacklist = _blacklist(db)
        revision = _revision(blacklist)
        position = journal_position(db)
        states = {s.period: s for s in db.scalars(select(RankingState))}
        recount = []
        try:
            for period in periods:
                state = states.get(period)
                if not _incremental(state, cutoff, True):
                    recount.append(period)
                    continue
                applied = _applied(db, period)
                if _revision(applied) != state.exclusion_revision:
                    recount.append(period)
                    continue
                before, after = set(applied.values()), set(blacklist.values())
                deltas = _changes(db, period, state, cutoff, position, before, after)
                work = prepared.get(period, {})
                if deltas is not None and after - before:
                    pairs, keys = work.get("hidden", (None, None))
                    if pairs != after - before:
                        continue  # The blacklist moved since it was read: next pass.
                    _hide(db, period, state.generation, keys, deltas)
                if deltas is not None and before - after:
                    pairs, read_at, counts = work.get("restored", (None, None, None))
                    if pairs != before - after:
                        continue  # The blacklist moved since it was read: next pass.
                    if counts is None:
                        recount.append(period)
                        continue
                    for key, count in counts.items():
                        _add(deltas, *key, count)
                    # Changes to these titles journaled after their plays were read.
                    late = _journal(
                        db,
                        period,
                        state.calculated_at,
                        read_at,
                        position,
                        lambda a, t, pairs=pairs: normalized_pair(a, t) in pairs,
                    )
                    for row in late:
                        _add(deltas, *row)
                if deltas is None:
                    recount.append(period)
                    continue
                deltas = {key: value for key, value in deltas.items() if value}
                if len(deltas) > REBUILD_ABOVE:
                    recount.append(period)
                    continue
                try:
                    _apply(db, *_plan(db, period, state.generation, deltas))
                except Inconsistent:
                    logger.warning("Classement %s incohérent : recomptage complet", period)
                    recount.append(period)
                    continue
                state.calculated_at, state.change_id = cutoff, position
                if state.exclusion_revision != revision:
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

    Periods move forward by their changes; those that cannot (first use, blacklist
    change, long interruption) are recounted, at most `recount_limit` per call."""
    cutoff = (now or datetime.now(UTC)).astimezone(UTC).replace(tzinfo=None, microsecond=0)
    selected = list(PERIODS if periods is None else periods)
    recount = _advance(factory, selected, cutoff)
    if recount_limit is not None:
        recount = recount[:recount_limit]
    generation = uuid4().hex
    try:
        for period in recount:
            _recount(factory, period, cutoff, generation)
    finally:
        if recount:
            # The replaced generation, or the rows of one that was not published.
            cleanup(factory)
    return recount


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
