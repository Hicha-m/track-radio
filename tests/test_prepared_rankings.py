import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.orm import sessionmaker

from app.models import (
    GlobalExclusion,
    Play,
    RankingChange,
    RankingCount,
    RankingState,
    Station,
)
from app.services.exclusions import canonical_exclusions, exclusion_id, normalized_pair
from app.services.prepared_rankings import PERIODS, read, refresh
from app.services.stats import cached_top
from app.services.track_identity import identity

NOW = datetime(2026, 11, 10, 12, 23, 17, tzinfo=UTC)


@pytest.fixture
def history(db):
    stations = [
        Station(name=f"Radio {n}", slug=f"radio-{n}", stream_url="https://example.test")
        for n in range(2)
    ]
    db.add_all(stations)
    db.flush()
    for i, delta in enumerate(
        [0, 1, 3600, 86400 - 1, 86400, 7 * 86400 - 1, 7 * 86400, 30 * 86400, 31 * 86400]
    ):
        at = NOW - timedelta(seconds=delta)
        db.add(
            Play(
                station_id=stations[i % 2].id,
                artist="ARTIST" if i % 2 else "Artist",
                title="Song" if i % 3 else "Other",
                detected_at=at,
                last_seen_at=at,
                source="json",
                raw_metadata=f"original-{i}",
            )
        )
    db.commit()
    return stations


def factory(db):
    @contextmanager
    def sessions():
        yield db

    return sessions


def journal(db):
    return db.scalar(select(func.coalesce(func.sum(RankingChange.delta), 0)))


@pytest.mark.regression
@pytest.mark.sanity
def test_journal_follows_insert_correction_bulk_delete_and_rollback(db, history):
    assert journal(db) == 9
    row = db.scalar(select(Play).order_by(Play.id))
    original = row.title
    before = db.scalar(select(func.count()).select_from(RankingChange))
    # A correction outside the ranking key (last_seen_at) is not journaled.
    db.execute(update(Play).where(Play.id == row.id).values(last_seen_at=NOW))
    db.commit()
    assert db.scalar(select(func.count()).select_from(RankingChange)) == before
    db.execute(
        update(Play)
        .where(Play.id == row.id)
        .values(title="Corrected", track_id=None, detected_at=NOW - timedelta(days=2))
    )
    db.commit()
    assert journal(db) == 9
    corrected = db.execute(
        select(RankingChange.title, RankingChange.delta).order_by(RankingChange.id.desc()).limit(2)
    ).all()
    assert set(corrected) == {("Corrected", 1), (original, -1)}
    db.execute(delete(Play).where(Play.id == row.id))
    db.flush()
    assert journal(db) == 8
    db.rollback()
    assert journal(db) == 9
    db.execute(delete(Play))
    db.commit()
    assert journal(db) == 0


@pytest.mark.parametrize("period", PERIODS)
def test_exact_boundaries_station_filters_and_legacy_identity(db, history, period):
    db.execute(update(Play).where(Play.id % 3 == 0).values(track_id=None))
    db.commit()
    refresh(factory(db), NOW)
    cutoff = NOW.replace(tzinfo=None)
    days = PERIODS[period]
    since = cutoff - timedelta(days=days) if days else None
    for stations in [(), (history[0].id,), tuple(s.id for s in history)]:
        expected = cached_top(db, None, since, cutoff, 100, "", stations)
        result = read(db, period, 100, station_ids=stations, now=NOW)
        assert [(r["artist"], r["title"], r["plays"]) for r in result["items"]] == list(expected)
        assert result["until"] == NOW and not result["stale"]
    assert db.scalar(select(func.count()).select_from(Play)) == 9


@pytest.mark.parametrize("admin", [False, True])
def test_visibility_invalidation_empty_and_stale_response(db, client, history, admin):
    refresh(factory(db), NOW)
    headers = {"Authorization": "Bearer test-admin-token"} if admin else {}
    params = {"period": "7", "exclusions": json.dumps([{"artist": "Artist", "title": "Other"}])}
    response = client.get("/api/stats/prepared", params=params, headers=headers)
    assert response.status_code == 200
    assert response.json()["stale"]
    assert all(t["title"] != "Other" for t in response.json()["items"])
    artist, title = normalized_pair("Artist", "Song")
    db.add(
        GlobalExclusion(
            id=exclusion_id(artist, title),
            artist=artist,
            title=title,
            artist_normalized=artist,
            title_normalized=title,
        )
    )
    db.commit()
    # Until the preparer catches up, the published view stays available with the new
    # blacklist applied at read: the ranking never disappears behind a 503.
    pending = client.get("/api/stats/prepared", params=params, headers=headers)
    assert pending.status_code == 200
    assert pending.json()["items"] == [] and pending.json()["stale"]
    refresh(factory(db), NOW)
    response = client.get("/api/stats/prepared", params=params, headers=headers)
    assert response.status_code == 200 and response.json()["items"] == []
    assert db.scalar(select(func.count()).select_from(Play)) == 9


def test_reader_does_not_touch_history_and_refresh_rollback_preserves_snapshot(db, history):
    refresh(factory(db), NOW)
    before = read(db, "7", 20, now=NOW)
    statements = []

    def capture(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(db.get_bind(), "before_cursor_execute", capture)
    try:
        assert read(db, "7", 20, now=NOW) == before
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", capture)
    assert not any("FROM plays" in sql for sql in statements)
    db.execute(delete(RankingCount))
    db.rollback()
    assert read(db, "7", 20, now=NOW) == before


def test_recount_failure_leaves_published_views_intact(db, history, monkeypatch):
    from app.services import prepared_rankings

    refresh(factory(db), NOW)
    previous = read(db, "7", 20, now=NOW)
    original = prepared_rankings.raw_counts
    calls = 0

    def fail_after_one_period(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("simulated preparation failure")
        return original(*args)

    monkeypatch.setattr(prepared_rankings, "raw_counts", fail_after_one_period)
    # Every period has to be counted again.
    monkeypatch.setattr(prepared_rankings, "_incremental", lambda *args: False)
    with pytest.raises(RuntimeError):
        refresh(factory(db), NOW + timedelta(seconds=30))
    assert read(db, "7", 20, now=NOW)["items"] == previous["items"]
    # Rows of the generation that failed were removed; only published rows remain.
    published = set(db.execute(select(RankingState.period, RankingState.generation)))
    stored = set(db.execute(select(RankingCount.period, RankingCount.generation).distinct()))
    assert stored == published


def test_incremental_failure_publishes_nothing(db, history, monkeypatch):
    from app.services import prepared_rankings

    refresh(factory(db), NOW)
    before = snapshot(db, NOW)
    states = db.execute(select(RankingState.period, RankingState.calculated_at)).all()
    db.add(
        Play(
            station_id=history[0].id,
            artist="Artist",
            title="Late",
            detected_at=NOW + timedelta(seconds=5),
            last_seen_at=NOW + timedelta(seconds=5),
            source="json",
            raw_metadata="late",
        )
    )
    db.commit()

    def fail(*args):
        raise RuntimeError("simulated write failure")

    monkeypatch.setattr(prepared_rankings, "_apply", fail)
    with pytest.raises(RuntimeError):
        refresh(factory(db), NOW + timedelta(minutes=1))
    assert db.execute(select(RankingState.period, RankingState.calculated_at)).all() == states
    assert snapshot(db, NOW) == before


def test_read_relies_on_prepared_blacklist_without_per_row_python_function(db, history):
    refresh(factory(db), NOW)

    def statements_of(call):
        captured = []

        def capture(conn, cursor, statement, *args):
            captured.append(statement)

        event.listen(db.get_bind(), "before_cursor_execute", capture)
        try:
            return call(), captured
        finally:
            event.remove(db.get_bind(), "before_cursor_execute", capture)

    result, plain = statements_of(lambda: read(db, "7", 20, now=NOW))
    assert result["items"]
    # Without personal exclusions no Python function runs per prepared row.
    assert not any("fold_text" in sql for sql in plain)
    hidden = canonical_exclusions(json.dumps([{"artist": "Artist", "title": "Other"}]))
    personal, filtered = statements_of(lambda: read(db, "7", 20, hidden, now=NOW))
    assert any("fold_text" in sql for sql in filtered)
    assert all(t["title"] != "Other" for t in personal["items"])


def snapshot(db, now):
    stations = [(), *[(s,) for s in db.scalars(select(Station.id))]]
    return {
        (period, selected): read(db, period, 100, station_ids=selected, now=now)["items"]
        for period in PERIODS
        for selected in stations
    }


def expected(db, now):
    cutoff = now.replace(tzinfo=None)
    stations = [(), *[(s,) for s in db.scalars(select(Station.id))]]
    return {
        (period, selected): [
            {"artist": a, "title": t, "plays": n}
            for a, t, n in cached_top(
                db,
                None,
                cutoff - timedelta(days=PERIODS[period]) if PERIODS[period] else None,
                cutoff,
                100,
                "",
                selected,
            )
        ]
        for period in PERIODS
        for selected in stations
    }


def test_corrections_and_blacklist_changes_match_a_full_rebuild(db, history):
    refresh(factory(db), NOW)
    generation = db.scalar(select(RankingCount.generation).limit(1))
    later = NOW + timedelta(minutes=10)
    first = db.scalar(select(Play).order_by(Play.id))
    db.execute(update(Play).where(Play.id == first.id).values(title="Corrected", track_id=None))
    db.execute(delete(Play).where(Play.id == first.id + 1))
    db.add(
        Play(
            station_id=history[1].id,
            artist=None,
            title="New",
            detected_at=later - timedelta(seconds=5),
            last_seen_at=later,
            source="json",
            raw_metadata="new",
        )
    )
    artist, title = normalized_pair("ARTIST", "Song")
    db.add(
        GlobalExclusion(
            id=exclusion_id(artist, title),
            artist=artist,
            title=title,
            artist_normalized=artist,
            title_normalized=title,
        )
    )
    db.commit()
    refresh(factory(db), later)
    assert snapshot(db, later) == expected(db, later)
    # The blacklist change was applied to the titles it hides, without recounting.
    assert set(db.scalars(select(RankingCount.generation).distinct())) == {generation}
    # A rebuild from scratch gives exactly the same views.
    incremental = snapshot(db, later)
    db.execute(delete(RankingCount))
    db.execute(delete(RankingState))
    db.commit()
    refresh(factory(db), later)
    assert snapshot(db, later) == incremental


def test_unchanged_counts_publish_without_rewriting_rows(db, history):
    refresh(factory(db), NOW)
    rows = db.execute(select(RankingCount.id, RankingCount.plays)).all()
    statements = []

    def capture(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(db.get_bind(), "before_cursor_execute", capture)
    try:
        refresh(factory(db), NOW)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", capture)
    assert db.execute(select(RankingCount.id, RankingCount.plays)).all() == rows
    assert not any(
        "INSERT INTO ranking_counts" in s or "UPDATE ranking_counts" in s for s in statements
    )


def test_large_difference_builds_a_new_generation_and_removes_the_old(db, history, monkeypatch):
    from app.services import prepared_rankings

    refresh(factory(db), NOW)
    old = db.scalar(select(RankingCount.generation).limit(1))
    db.execute(delete(Play).where(Play.id % 2 == 0))
    db.commit()
    monkeypatch.setattr(prepared_rankings, "REBUILD_ABOVE", 0)
    later = NOW + timedelta(minutes=1)
    refresh(factory(db), later)
    generations = set(db.scalars(select(RankingCount.generation).distinct()))
    assert len(generations) == 1 and old not in generations
    assert snapshot(db, later) == expected(db, later)


def test_periods_follow_their_cadence_and_a_blacklist_change_refreshes_all(db, history):
    from app.services.prepared_rankings import INTERVALS, due, refresh_due

    assert due(db, NOW) == list(PERIODS)
    # One period is counted per pass; the others follow on the next passes.
    assert refresh_due(factory(db), NOW) == list(PERIODS)
    assert db.scalar(select(func.count()).select_from(RankingState)) == 1
    while due(db, NOW):
        refresh_due(factory(db), NOW)
    assert db.scalar(select(func.count()).select_from(RankingState)) == len(PERIODS)
    assert due(db, NOW + timedelta(seconds=INTERVALS["1"] - 1)) == []
    assert due(db, NOW + timedelta(seconds=INTERVALS["1"])) == ["1", "7"]
    assert due(db, NOW + timedelta(seconds=INTERVALS["7"])) == ["1", "7"]
    assert due(db, NOW + timedelta(seconds=INTERVALS["30"])) == ["1", "7", "30"]
    assert due(db, NOW + timedelta(seconds=INTERVALS["all"])) == list(PERIODS)
    refresh_due(factory(db), NOW + timedelta(seconds=INTERVALS["1"]))
    assert read(db, "1", 1)["calculated_at"] == NOW + timedelta(seconds=INTERVALS["1"])
    assert read(db, "all", 1)["calculated_at"] == NOW
    artist, title = normalized_pair("Artist", "Song")
    db.add(
        GlobalExclusion(
            id=exclusion_id(artist, title),
            artist=artist,
            title=title,
            artist_normalized=artist,
            title_normalized=title,
        )
    )
    db.commit()
    assert due(db, NOW + timedelta(seconds=61)) == list(PERIODS)


def test_journal_is_pruned_once_every_period_applied_it(db, history):
    refresh(factory(db), NOW)
    assert db.scalar(select(func.count()).select_from(RankingChange)) == 9
    refresh(factory(db), NOW + timedelta(minutes=1))
    assert db.scalar(select(func.count()).select_from(RankingChange)) == 0
    db.add(
        Play(
            station_id=history[0].id,
            artist="Artist",
            title="Next",
            detected_at=NOW + timedelta(minutes=1, seconds=10),
            last_seen_at=NOW + timedelta(minutes=1, seconds=10),
            source="json",
            raw_metadata="next",
        )
    )
    db.commit()
    later = NOW + timedelta(minutes=2)
    refresh(factory(db), later)
    assert snapshot(db, later) == expected(db, later)


@pytest.mark.regression
@pytest.mark.sanity
def test_incremental_refresh_reads_only_recent_and_expiring_plays(db, history):
    refresh(factory(db), NOW)
    statements = []

    def capture(conn, cursor, statement, parameters, *args):
        statements.append((statement, parameters))

    event.listen(db.get_bind(), "before_cursor_execute", capture)
    try:
        refresh(factory(db), NOW + timedelta(minutes=1))
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", capture)
    reads = [sql for sql, _ in statements if "FROM plays" in sql]
    # Entering and leaving plays of the three windows, and the entering plays of
    # the whole history: every read is bounded by detected_at on both sides.
    assert len(reads) == 7
    assert all("plays.detected_at >= ?" in sql and "plays.detected_at < ?" in sql for sql in reads)
    assert not any("ranking_fresh" in sql for sql, _ in statements)


def test_a_long_interruption_recounts_the_windows(db, history):
    refresh(factory(db), NOW)
    later = NOW + timedelta(days=20)
    assert refresh(factory(db), later) == ["1", "7", "30"]
    assert snapshot(db, later) == expected(db, later)


@pytest.mark.parametrize("seed", range(6))
def test_random_changes_applied_incrementally_match_a_full_count(db, history, seed):
    import random

    rng = random.Random(seed)
    stations = [s.id for s in history]
    titles = [
        ("Artist", "Song"),
        ("ARTIST", "Song"),
        (None, "Song"),
        ("Other", "Hit"),
        ("L’Artiste", "C'est l’été"),
        ("l'artiste", "C’est l'été"),
        ("Café", "Été  Indien"),
    ]
    moment = NOW
    refresh(factory(db), moment)
    for _ in range(25):
        moment += timedelta(minutes=rng.choice([1, 7, 90, 6 * 60, 3 * 1440]))
        for _ in range(rng.randint(0, 6)):
            operation = rng.random()
            ids = db.scalars(select(Play.id)).all()
            if operation < 0.5 or not ids:
                artist, title = rng.choice(titles)
                # Late observations too: the source dated them before the last refresh.
                at = moment - timedelta(minutes=rng.choice([0, 1, 30, 2000, 50000]))
                db.add(
                    Play(
                        station_id=rng.choice(stations),
                        artist=artist,
                        title=title,
                        detected_at=at,
                        last_seen_at=at,
                        source="json",
                        raw_metadata="random",
                    )
                )
            elif operation < 0.8:
                artist, title = rng.choice(titles)
                db.execute(
                    update(Play)
                    .where(Play.id == rng.choice(ids))
                    .values(
                        artist=artist,
                        title=title,
                        # As admin corrections do; None stands for legacy plays.
                        track_id=None if rng.random() < 0.1 else identity(artist, title),
                        detected_at=moment - timedelta(hours=rng.randint(0, 900)),
                    )
                )
            else:
                db.execute(delete(Play).where(Play.id == rng.choice(ids)))
        # Hide or restore titles, apostrophe and spacing variants included.
        if rng.random() < 0.4:
            artist, title = normalized_pair(*rng.choice(titles))
            key = exclusion_id(artist, title)
            if db.get(GlobalExclusion, key):
                db.execute(delete(GlobalExclusion).where(GlobalExclusion.id == key))
            else:
                db.add(
                    GlobalExclusion(
                        id=key,
                        artist=artist,
                        title=title,
                        artist_normalized=artist,
                        title_normalized=title,
                    )
                )
        db.commit()
        refresh(factory(db), moment)
        assert snapshot(db, moment) == expected(db, moment)


@pytest.mark.parametrize("period", PERIODS)
def test_staleness_follows_the_period_cadence(db, history, period):
    from app.services.prepared_rankings import stale_after

    refresh(factory(db), NOW)
    limit = stale_after(period)
    assert limit >= 60
    fresh = read(db, period, 5, now=NOW + timedelta(seconds=limit))
    late = read(db, period, 5, now=NOW + timedelta(seconds=limit + 1))
    assert not fresh["stale"] and late["stale"] and fresh["stale_after"] == limit


def test_blacklist_change_is_applied_at_read_until_prepared(db, history):
    refresh(factory(db), NOW)
    before = read(db, "all", 100, now=NOW)
    hidden = before["items"][0]
    artist, title = normalized_pair(hidden["artist"], hidden["title"])
    db.add(
        GlobalExclusion(
            id=exclusion_id(artist, title),
            artist=artist,
            title=title,
            artist_normalized=artist,
            title_normalized=title,
        )
    )
    db.commit()
    pending = read(db, "all", 100, now=NOW)
    assert pending["stale"] and pending["pending"] and not before["pending"]
    assert pending["calculated_at"] == before["calculated_at"]
    assert pending["items"] == [
        t
        for t in before["items"]
        if (t["artist"], t["title"]) != (hidden["artist"], hidden["title"])
    ]
    refresh(factory(db), NOW)
    prepared = read(db, "all", 100, now=NOW)
    assert not prepared["stale"] and not prepared["pending"]
    assert prepared["items"] == pending["items"]


def test_repeated_reads_reuse_the_published_result_until_the_next_publication(db, history):
    refresh(factory(db), NOW)
    statements = []

    def capture(conn, cursor, statement, *args):
        statements.append(statement)

    first = read(db, "7", 20, now=NOW)
    event.listen(db.get_bind(), "before_cursor_execute", capture)
    try:
        assert read(db, "7", 20, now=NOW) == first
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", capture)
    # Only the state and the blacklist revision were read again, not the counts.
    assert not any("ranking_counts" in sql for sql in statements)
    db.add(
        Play(
            station_id=history[0].id,
            artist="Artist",
            title="Fresh",
            detected_at=NOW + timedelta(seconds=10),
            last_seen_at=NOW + timedelta(seconds=10),
            source="json",
            raw_metadata="fresh",
        )
    )
    db.commit()
    refresh(factory(db), NOW + timedelta(seconds=30))
    later = read(db, "7", 20, now=NOW + timedelta(seconds=30))
    assert later["calculated_at"] == NOW + timedelta(seconds=30)
    assert any(t["title"] == "Fresh" for t in later["items"])


@pytest.mark.regression
@pytest.mark.sanity
def test_views_published_before_the_journal_start_from_its_beginning(db, history):
    """Migration 0021 leaves views without position: no recount, which a small
    server cannot afford for long periods, but every journaled change applies."""
    refresh(factory(db), NOW)
    generations = set(db.execute(select(RankingState.period, RankingState.generation)))
    db.execute(update(RankingState).values(change_id=None))
    db.execute(delete(RankingChange))
    db.commit()
    first = db.scalar(select(Play).order_by(Play.id))
    db.execute(update(Play).where(Play.id == first.id).values(title="Corrected"))
    db.add(
        Play(
            station_id=history[0].id,
            artist="Artist",
            title="Late",
            detected_at=NOW - timedelta(hours=2),
            last_seen_at=NOW,
            source="json",
            raw_metadata="late",
        )
    )
    db.commit()
    later = NOW + timedelta(minutes=3)
    assert refresh(factory(db), later) == []
    assert set(db.execute(select(RankingState.period, RankingState.generation))) == generations
    assert snapshot(db, later) == expected(db, later)


def hide(db, artist, title):
    artist, title = normalized_pair(artist, title)
    db.add(
        GlobalExclusion(
            id=exclusion_id(artist, title),
            artist=artist,
            title=title,
            artist_normalized=artist,
            title_normalized=title,
        )
    )
    db.commit()


@pytest.mark.regression
@pytest.mark.sanity
def test_hiding_and_restoring_a_title_touch_only_its_rows(db, history):
    db.add(
        Play(
            station_id=history[0].id,
            artist="L’Artiste",
            title="C'est l’été",
            detected_at=NOW - timedelta(hours=3),
            last_seen_at=NOW,
            source="json",
            raw_metadata="variant",
        )
    )
    db.commit()
    refresh(factory(db), NOW)
    generations = set(db.execute(select(RankingState.period, RankingState.generation)))
    statements = []

    def capture(conn, cursor, statement, *args):
        statements.append(statement)

    hide(db, "l'artiste", "c’est l'été")
    later = NOW + timedelta(minutes=1)
    event.listen(db.get_bind(), "before_cursor_execute", capture)
    try:
        assert refresh(factory(db), later) == []
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", capture)
    assert snapshot(db, later) == expected(db, later)
    assert all("été" not in t["title"] for t in read(db, "all", 100, now=later)["items"])
    # No pass over the history: plays are read by time window only.
    assert not any("FROM plays" in sql and "detected_at >=" not in sql for sql in statements)
    db.execute(delete(GlobalExclusion))
    db.commit()
    restored = NOW + timedelta(minutes=2)
    assert refresh(factory(db), restored) == []
    assert snapshot(db, restored) == expected(db, restored)
    assert any("été" in t["title"] for t in read(db, "all", 100, now=restored)["items"])
    assert set(db.execute(select(RankingState.period, RankingState.generation))) == generations


def test_restoring_with_anonymous_plays_recounts_exactly(db, history):
    db.execute(update(Play).where(Play.id % 2 == 0).values(track_id=None))
    db.commit()
    hide(db, "Artist", "Song")
    refresh(factory(db), NOW)
    db.execute(delete(GlobalExclusion))
    db.commit()
    later = NOW + timedelta(minutes=1)
    # Plays without identity cannot be found by it: those periods are recounted.
    assert refresh(factory(db), later) == list(PERIODS)
    assert snapshot(db, later) == expected(db, later)


@pytest.mark.regression
@pytest.mark.sanity
def test_blacklist_titles_are_found_before_taking_the_write_lock(db, history, monkeypatch):
    """On a small server, normalizing every prepared title takes seconds: the
    collector, waiting for the lock at most 5 s, must not wait for it."""
    from app.services import prepared_rankings

    refresh(factory(db), NOW)
    locked = []
    under_lock = []
    original_lock, original_hidden_keys = prepared_rankings._lock, prepared_rankings._hidden_keys

    def lock(db):
        locked.append(True)
        return original_lock(db)

    def hidden_keys(*args):
        under_lock.append(bool(locked))
        return original_hidden_keys(*args)

    monkeypatch.setattr(prepared_rankings, "_lock", lock)
    monkeypatch.setattr(prepared_rankings, "_hidden_keys", hidden_keys)
    hide(db, "Artist", "Song")
    later = NOW + timedelta(minutes=1)
    assert refresh(factory(db), later) == []
    assert under_lock == [False] * len(PERIODS)
    assert snapshot(db, later) == expected(db, later)


@pytest.mark.regression
@pytest.mark.sanity
def test_loop_keeps_views_moving_while_a_recount_runs_in_the_background(tmp_path, monkeypatch):
    import asyncio
    import threading

    from sqlalchemy.orm import sessionmaker

    from app.database import make_engine
    from app.models import Base, RankingExclusion
    from app.services import prepared_rankings

    engine = make_engine(f"sqlite:///{tmp_path / 'loop.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    now = datetime.now(UTC)
    with sessions() as db:
        station = Station(name="Radio", slug="radio", stream_url="https://example.test")
        db.add(station)
        db.flush()
        for minutes in (1, 90, 3000):
            at = now - timedelta(minutes=minutes)
            db.add(
                Play(
                    station_id=station.id,
                    artist="Artist",
                    title="Song",
                    detected_at=at,
                    last_seen_at=at,
                    source="json",
                    raw_metadata="song",
                )
            )
        db.commit()
    refresh(sessions, now - timedelta(seconds=5))
    with sessions() as db:
        # A blacklist the view does not match: it needs a recount.
        db.add(RankingExclusion(period="all", id="x", artist_normalized="", title_normalized="x"))
        db.commit()
        before = {s.period: s.calculated_at for s in db.scalars(select(RankingState))}
    release, recounts = threading.Event(), []

    def slow_recount(factory, period):
        recounts.append(period)
        release.wait(10)

    monkeypatch.setattr(prepared_rankings, "_recount_now", slow_recount)
    monkeypatch.setattr(prepared_rankings, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(prepared_rankings, "INTERVALS", {p: 0 for p in PERIODS})

    async def run():
        task = asyncio.create_task(prepared_rankings.loop(sessions))
        await asyncio.sleep(2.5)
        release.set()
        task.cancel()

    asyncio.run(run())
    with sessions() as db:
        after = {s.period: s.calculated_at for s in db.scalars(select(RankingState))}
    assert recounts == ["all"]
    assert all(after[p] > before[p] for p in ("1", "7", "30"))
    assert after["all"] == before["all"]
    engine.dispose()


@pytest.mark.regression
@pytest.mark.sanity
def test_the_write_lock_only_covers_journal_entries_and_writes(db, history, monkeypatch):
    """Reading plays on a slow disk takes seconds: never while other writers wait."""
    from app.services import prepared_rankings

    refresh(factory(db), NOW)
    hide(db, "Artist", "Song")
    statements, locked = [], []
    original_lock, original_prepare = prepared_rankings._lock, prepared_rankings._prepare

    def lock(db):
        locked.append(True)
        return original_lock(db)

    def prepare(*args):
        result = original_prepare(*args)
        # The collector records a play between the snapshot and the write.
        db.add(
            Play(
                station_id=history[0].id,
                artist="Artist",
                title="Meanwhile",
                detected_at=NOW + timedelta(seconds=30),
                last_seen_at=NOW + timedelta(seconds=30),
                source="json",
                raw_metadata="meanwhile",
            )
        )
        db.commit()
        return result

    def capture(conn, cursor, statement, *args):
        if locked:
            statements.append(statement)

    monkeypatch.setattr(prepared_rankings, "_lock", lock)
    monkeypatch.setattr(prepared_rankings, "_prepare", prepare)
    event.listen(db.get_bind(), "before_cursor_execute", capture)
    later = NOW + timedelta(minutes=1)
    try:
        assert refresh(factory(db), later) == []
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", capture)
    assert statements and not any("FROM plays" in sql for sql in statements)
    assert snapshot(db, later) == expected(db, later)
    assert any(t["title"] == "Meanwhile" for t in read(db, "1", 100, now=later)["items"])


def test_the_stored_first_titles_equal_the_ranking_and_never_outlive_it(tmp_path):
    from app.database import make_engine
    from app.models import Base, Play, Station
    from app.services import prepared_rankings as rankings

    engine = make_engine(f"sqlite:///{tmp_path / 'top.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    now = datetime.now(UTC).replace(microsecond=0)

    def add(title, count):
        with factory() as db:
            db.add_all(
                Play(
                    station_id=1,
                    artist="A",
                    title=title,
                    detected_at=now - timedelta(minutes=5 + n),
                    last_seen_at=now,
                    raw_metadata="x",
                    source="icy",
                )
                for n in range(count)
            )
            db.commit()

    with factory() as db:
        db.add(Station(id=1, name="R", slug="r", stream_url="x"))
        db.commit()
    for n in range(8):
        add(f"T{n}", n + 1)
    rankings.refresh(factory, now)

    def both(limit):
        with factory() as db:
            state = rankings._state_key(db, "7", None)
            stored = rankings._stored_top(db, "7", state)
            rows = rankings._ranked(db, "7", limit, "", None, (), False)
        return stored, [[r.artist, r.title, r.plays] for r in rows]

    stored, ranked = both(100)
    assert stored == ranked and len(stored) == 8
    with factory() as db:
        rankings._results.clear()
        assert [i["title"] for i in rankings.read(db, "7", 3)["items"]] == ["T7", "T6", "T5"]
    # A view published without its first titles yet: they are computed, never served old.
    add("T0", 20)
    rankings._advance(factory, ["7"], (now + timedelta(minutes=1)).replace(tzinfo=None))
    with factory() as db:
        assert rankings._stored_top(db, "7", rankings._state_key(db, "7", None)) is None
        assert rankings.read(db, "7", 1)["items"][0]["title"] == "T0"
    engine.dispose()
