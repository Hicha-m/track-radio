"""What runs every minute or on every visit must not cost more as history grows.

The long history holds 20 times the plays of the short one over the same titles.
An operation scanning the history would cost about 20 times more: the bound of 1.5
leaves room for index depth only. Absolute ceilings catch an operation that became
expensive on both."""

from datetime import UTC, timedelta

import pytest
from sqlalchemy import delete, select

from app.models import GlobalExclusion, Play, RankingState
from app.services.exclusions import exclusion_id, global_revision, normalized_pair
from app.services.prepared_rankings import PERIODS, read, refresh
from app.services.station_now_playing import now_playing
from app.services.track_identity import identity

from .conftest import NOW, growth

pytestmark = [pytest.mark.regression, pytest.mark.sanity]


def check(short, long, ceiling):
    assert long <= 1.5 * short + 20_000, f"cost grows with history: {short} -> {long}"
    assert long <= ceiling, f"cost {long} above its ceiling {ceiling}"


def latest(factory):
    with factory() as db:
        moment = max(s.calculated_at for s in db.scalars(select(RankingState)))
    return moment.replace(tzinfo=UTC)


def test_histories_differ_by_a_factor_of_twenty(histories):
    assert histories[60]["plays"] >= 19 * histories[3]["plays"]


def test_incremental_refresh(histories):
    def operation(factory, days):
        at = latest(factory) + timedelta(minutes=1)
        with factory() as db:
            for station in (1, 2, 3):
                db.add(
                    Play(
                        station_id=station,
                        artist="Artist 1",
                        title="Title 41",
                        detected_at=at - timedelta(seconds=30),
                        last_seen_at=at,
                        source="json",
                        raw_metadata="raw",
                    )
                )
            db.commit()
        assert refresh(factory, at) == []

    check(*growth(histories, operation), ceiling=3_000_000)


def test_blacklist_hide_and_restore(histories):
    def operation(factory, days):
        artist, title = normalized_pair("Artist 2", "Title 42")
        with factory() as db:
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
        assert refresh(factory, latest(factory) + timedelta(minutes=1)) == []
        with factory() as db:
            db.execute(delete(GlobalExclusion))
            db.commit()
        assert refresh(factory, latest(factory) + timedelta(minutes=1)) == []

    short, long = growth(histories, operation)
    # Restoring reads the title's plays by identity: they grow with the history (the
    # title's share is the same in both), but never the whole history.
    assert long <= 25 * short and long <= 40_000_000


@pytest.mark.parametrize("period", PERIODS)
def test_prepared_read(histories, period):
    from app.services import prepared_rankings

    def operation(factory, days):
        prepared_rankings._results.clear()
        with factory() as db:
            assert read(db, period, 20)["items"]

    check(*growth(histories, operation), ceiling=2_000_000)


def test_now_playing_and_blacklist_revision(histories):
    def operation(factory, days):
        with factory() as db:
            now_playing(db)
            global_revision(db)

    check(*growth(histories, operation), ceiling=500_000)


def test_home_page(histories):
    from fastapi.testclient import TestClient

    from app import main
    from app.database import get_db
    from app.services import prepared_rankings

    def operation(factory, days):
        def session():
            with factory() as db:
                yield db

        main.app.dependency_overrides[get_db] = session
        main._served.clear()
        prepared_rankings._results.clear()
        try:
            with TestClient(main.app) as client:
                page = client.get("/", params={"days": "7"})
        finally:
            main.app.dependency_overrides.clear()
        assert page.status_code == 200 and "Title" in page.text

    check(*growth(histories, operation), ceiling=3_000_000)


def test_synthetic_plays_carry_their_identity(histories):
    with histories[3]["factory"]() as db:
        play = db.scalar(select(Play).limit(1))
        assert play.track_id == identity(play.artist, play.title)
    assert NOW.tzinfo is not None


def test_searching_titles(histories):
    """The default search grouped every play: more than 10 s on a year of history."""
    from app.services.explorer import ExploreFilters, query_results

    def operation(factory, days):
        with factory() as db:
            for filters in ({}, {"q": "title 12"}, {"sort": "frequency"}):
                query_results(db, ExploreFilters(view="tracks", **filters))

    check(*growth(histories, operation), ceiling=6_000_000)


def test_values_long_to_read_come_last_in_the_catalogue(histories):
    """SQLite reaches a column by reading those before it: with 26 KiB of proposals
    before the state, finding what to enrich read the whole catalogue every 20 s."""
    from sqlalchemy import text

    with histories[3]["factory"]() as db:
        columns = [row[1] for row in db.execute(text("PRAGMA table_info(track_metadata)"))]
    assert columns[-3:] == ["candidates", "lyrics_candidates", "attempts"]


def test_the_enrichment_queue_reads_only_what_is_pending(histories):
    from datetime import datetime

    from sqlalchemy import event

    from app.services.catalog import _enrichment_pending

    factory = histories[3]["factory"]
    engine, seen = factory.kw["bind"], []

    def record(_connection, _cursor, statement, parameters, *_):
        seen.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", record)
    try:
        _enrichment_pending(factory, {"a": 1}, datetime.now(UTC))
    finally:
        event.remove(engine, "before_cursor_execute", record)
    with engine.connect() as connection:
        plan = [
            row[3]
            for row in connection.exec_driver_sql("EXPLAIN QUERY PLAN " + seen[0][0], seen[0][1])
        ]
    reads = [step for step in plan if "track_metadata" in step]
    assert reads and all("ix_track_metadata_pending" in step for step in reads), plan
