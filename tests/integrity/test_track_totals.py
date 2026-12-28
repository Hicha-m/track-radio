"""Totals by title and station always equal a recount of the plays."""

from datetime import UTC, datetime, timedelta

from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.models import Base, Play, Station
from app.services.explorer import ExploreFilters, query_results

START = datetime(2026, 1, 1, tzinfo=UTC)
RECOUNT = """SELECT station_id, track_id, artist, title, count(*), min(detected_at),
    max(detected_at) FROM plays GROUP BY station_id, track_id, artist, title"""
STORED = "SELECT station_id, track_id, artist, title, plays, first_at, last_at FROM track_totals"
PLAYS = st.tuples(st.integers(1, 2), st.integers(0, 3), st.integers(0, 6))
STEPS = st.lists(
    st.one_of(
        st.tuples(st.just("add"), PLAYS),
        st.tuples(st.just("remove"), st.integers(0, 50)),
        st.tuples(st.just("retitle"), st.integers(0, 50), st.integers(0, 3)),
        st.tuples(st.just("move"), st.integers(0, 50), st.integers(0, 6)),
        st.tuples(st.just("anonymous"), st.integers(0, 50)),
    ),
    max_size=30,
)
# The same title, spelled twice, and an unknown artist.
NAMES = [("Artist", "One"), ("ARTIST", "one"), (None, "Two"), ("Other", "Three")]


def play(station, name, hour):
    artist, title = NAMES[name]
    at = START + timedelta(hours=hour)
    return Play(
        station_id=station,
        artist=artist,
        title=title,
        detected_at=at,
        last_seen_at=at,
        raw_metadata="x",
        source="icy",
    )


def rows(db, sql):
    return sorted(map(tuple, db.execute(text(sql))), key=repr)


@settings(max_examples=60, deadline=None)
@given(STEPS)
def test_totals_equal_a_recount_after_any_sequence_of_changes(steps):
    from app.services.search_text import register_search

    engine = create_engine("sqlite://")
    register_search(engine.raw_connection().driver_connection, None)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all(Station(id=n, name=f"R{n}", slug=f"r{n}", stream_url="x") for n in (1, 2))
        db.commit()
        for step, *values in steps:
            ids = list(db.execute(text("SELECT id FROM plays ORDER BY id")).scalars())
            if step == "add":
                db.add(play(*values[0]))
            elif ids:
                row = db.get(Play, ids[values[0] % len(ids)])
                if step == "remove":
                    db.delete(row)
                elif step == "retitle":
                    row.artist, row.title = NAMES[values[1]]
                elif step == "move":
                    row.detected_at = START + timedelta(hours=values[1])
                else:
                    row.track_id = None  # Plays older than identities.
            db.commit()
            assert rows(db, STORED) == rows(db, RECOUNT)
        # The fast search gives what grouping every play gives (a date filter which
        # excludes nothing forces it).
        for sort in ("newest", "oldest", "artist", "title", "frequency"):
            for extra in ({}, {"q": "one"}, {"station_ids": "2"}, {"min_plays": 2}):
                fast = query_results(db, ExploreFilters(view="tracks", sort=sort, **extra))
                slow = query_results(
                    db, ExploreFilters(view="tracks", sort=sort, since=START, **extra)
                )
                assert fast["items"] == slow["items"]
    engine.dispose()
