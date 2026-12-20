import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, event, func, select, update

from app.models import GlobalExclusion, Play, PlayCount, RankingCount, RankingState, Station
from app.services.exclusions import canonical_exclusions, exclusion_id, normalized_pair
from app.services.prepared_rankings import PERIODS, read, refresh
from app.services.stats import cached_top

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


def test_counts_follow_insert_correction_bulk_delete_and_rollback(db, history):
    assert db.scalar(select(func.sum(PlayCount.plays))) == 9
    row = db.scalar(select(Play).order_by(Play.id))
    old = row.title
    db.execute(
        update(Play)
        .where(Play.id == row.id)
        .values(title="Corrected", track_id=None, detected_at=NOW - timedelta(days=2))
    )
    db.commit()
    assert db.scalar(select(func.sum(PlayCount.plays))) == 9
    assert db.scalar(select(PlayCount.plays).where(PlayCount.title == "Corrected")) == 1
    db.execute(delete(Play).where(Play.id == row.id))
    db.flush()
    assert db.scalar(select(func.sum(PlayCount.plays))) == 8
    db.rollback()
    assert db.scalar(select(func.sum(PlayCount.plays))) == 9
    db.execute(delete(Play))
    db.commit()
    assert db.scalar(select(func.count()).select_from(PlayCount)) == 0
    assert old in {"Song", "Other"}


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
    assert not any("FROM plays" in sql or "FROM play_counts" in sql for sql in statements)
    db.execute(delete(RankingCount))
    db.rollback()
    assert read(db, "7", 20, now=NOW) == before


def test_staging_failure_leaves_published_views_intact(db, history, monkeypatch):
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
    with pytest.raises(RuntimeError):
        refresh(factory(db), NOW + timedelta(seconds=30))
    assert read(db, "7", 20, now=NOW) == previous
    assert db.scalar(select(func.count(func.distinct(RankingCount.generation)))) == 1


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


def test_incremental_refresh_writes_only_changes_and_matches_a_full_rebuild(db, history):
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
    # The published rows were changed in place: no second generation was built.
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
    assert refresh_due(factory(db), NOW) == list(PERIODS)
    assert due(db, NOW + timedelta(seconds=INTERVALS["1"] - 1)) == []
    assert due(db, NOW + timedelta(seconds=INTERVALS["1"])) == ["1"]
    assert due(db, NOW + timedelta(seconds=INTERVALS["7"])) == ["1", "7"]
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
    assert due(db, NOW + timedelta(seconds=1)) == list(PERIODS)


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
