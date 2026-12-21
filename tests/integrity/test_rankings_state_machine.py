"""Rankings stay exactly equal to a full recount, whatever happens in any order.

Hypothesis drives sequences of collections, late observations, corrections,
deletions, blacklist changes and time jumps, checks every view after each
refresh, and shrinks a failure to its shortest sequence."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from sqlalchemy import create_engine, delete, event, select, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import Base, GlobalExclusion, Play, Station
from app.services import prepared_rankings
from app.services.exclusions import exclusion_id, normalized_pair
from app.services.prepared_rankings import PERIODS, read, refresh
from app.services.search_text import register_search
from app.services.stats import cached_top
from app.services.track_identity import identity

START = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
SPELLINGS = [
    ("Artist", "Song"),
    ("ARTIST", "song"),
    (None, "Song"),
    ("L’Artiste", "C'est l’été"),
    ("l'artiste", "C’est  l'été"),
    ("Other", "Hit"),
]


class Rankings(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        event.listen(engine, "connect", register_search)
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine, expire_on_commit=False)()
        self.stations = []
        for n in range(2):
            station = Station(name=f"Radio {n}", slug=f"radio-{n}", stream_url="https://x.test")
            self.db.add(station)
            self.db.flush()
            self.stations.append(station.id)
        self.db.commit()
        self.now = START
        prepared_rankings._results.clear()
        self.refresh()

    @contextmanager
    def sessions(self):
        yield self.db

    def refresh(self):
        refresh(self.sessions, self.now)
        self.checked = False

    def plays(self):
        return self.db.scalars(select(Play.id)).all()

    @rule(
        spelling=st.sampled_from(SPELLINGS),
        station=st.integers(0, 1),
        late=st.sampled_from([0, 1, 30, 600, 3000, 50000]),
    )
    def collect(self, spelling, station, late):
        at = self.now - timedelta(minutes=late)
        self.db.add(
            Play(
                station_id=self.stations[station],
                artist=spelling[0],
                title=spelling[1],
                detected_at=at,
                last_seen_at=at,
                source="json",
                raw_metadata="x",
            )
        )
        self.db.commit()

    @precondition(lambda self: self.plays())
    @rule(data=st.data(), spelling=st.sampled_from(SPELLINGS), hours=st.integers(0, 2000))
    def correct(self, data, spelling, hours):
        target = data.draw(st.sampled_from(self.plays()))
        self.db.execute(
            update(Play)
            .where(Play.id == target)
            .values(
                artist=spelling[0],
                title=spelling[1],
                # Admin corrections recompute the identity (data_admin).
                track_id=identity(*spelling),
                detected_at=self.now - timedelta(hours=hours),
            )
        )
        self.db.commit()

    @precondition(lambda self: self.plays())
    @rule(data=st.data())
    def remove(self, data):
        target = data.draw(st.sampled_from(self.plays()))
        self.db.execute(delete(Play).where(Play.id == target))
        self.db.commit()

    @rule(spelling=st.sampled_from(SPELLINGS))
    def toggle_blacklist(self, spelling):
        artist, title = normalized_pair(*spelling)
        key = exclusion_id(artist, title)
        if self.db.get(GlobalExclusion, key):
            self.db.execute(delete(GlobalExclusion).where(GlobalExclusion.id == key))
        else:
            self.db.add(
                GlobalExclusion(
                    id=key,
                    artist=artist,
                    title=title,
                    artist_normalized=artist,
                    title_normalized=title,
                )
            )
        self.db.commit()

    @rule(minutes=st.sampled_from([1, 5, 90, 1440, 5000, 20000, 50000]))
    def time_passes(self, minutes):
        self.now += timedelta(minutes=minutes)
        self.refresh()

    @rule()
    def preparer_runs(self):
        self.refresh()

    @invariant()
    def views_equal_a_full_recount(self):
        if self.checked:
            return
        from app.services.stats import _cache

        _cache.clear()  # The full recount is the oracle: never a cached answer.
        cutoff = self.now.replace(tzinfo=None)
        for period, days in PERIODS.items():
            for selection in [(), *[(s,) for s in self.stations]]:
                expected = [
                    {"artist": a, "title": t, "plays": n}
                    for a, t, n in cached_top(
                        self.db,
                        None,
                        cutoff - timedelta(days=days) if days else None,
                        cutoff,
                        100,
                        "",
                        selection,
                    )
                ]
                prepared_rankings._results.clear()
                found = read(self.db, period, 100, station_ids=selection, now=self.now)
                assert found["items"] == expected, (period, selection)
        self.checked = True

    def teardown(self):
        self.db.close()


Rankings.TestCase.settings = settings(max_examples=40, stateful_step_count=30, deadline=None)
test_rankings_match_a_full_recount = Rankings.TestCase
