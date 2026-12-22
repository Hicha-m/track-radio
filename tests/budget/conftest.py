"""Histories of different lengths over one catalogue, and an SQL cost meter.

The meter counts SQLite virtual machine instructions through the progress handler:
a deterministic measure, the same on a laptop and on a small server, unlike a
duration. A cost growing with the length of the history is what saturated
production in December 2026."""

import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from app.database import make_engine
from app.services.track_identity import identity

STEP = 100
NOW = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=2)
TITLES = 300
STATIONS = 8


class Meter:
    def __init__(self):
        self.calls, self.active = 0, False

    def tick(self):
        if self.active:
            self.calls += 1
        return 0

    @contextmanager
    def measure(self):
        self.calls, self.active = 0, True
        try:
            yield self
        finally:
            self.active = False

    @property
    def instructions(self):
        return self.calls * STEP


def history(path, days):
    """Plays of a fixed catalogue, one per station every 4 minutes, over `days` days."""
    with sqlite3.connect(path) as connection:
        connection.executemany(
            "INSERT INTO stations (id, name, slug, stream_url, source_type, enabled, "
            "config_enabled, configured, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (n, f"Radio {n}", f"radio-{n}", "https://example.test", "json", 1, 1, 1, NOW)
                for n in range(1, STATIONS + 1)
            ],
        )
        rows, moment, n = [], NOW - timedelta(days=days), 0
        while moment < NOW:
            at = moment.replace(tzinfo=None).isoformat(sep=" ")
            for station in range(1, STATIONS + 1):
                number = (n * 7 + station * 13) % TITLES
                artist, title = f"Artist {number % 40}", f"Title {number}"
                rows.append(
                    (identity(artist, title), station, artist, title, "raw", at, at, "json")
                )
                n += 1
            moment += timedelta(minutes=4)
        connection.executemany(
            "INSERT INTO plays (track_id, station_id, artist, title, raw_metadata, "
            "detected_at, last_seen_at, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        return len(rows)


@pytest.fixture(scope="module")
def histories(tmp_path_factory):
    """Two migrated databases: 3 days and 60 days of history, same catalogue."""
    from alembic import command
    from alembic.config import Config

    from app.config import settings
    from app.services.prepared_rankings import refresh

    built = {}
    for days in (3, 60):
        path = tmp_path_factory.mktemp(f"history-{days}") / "radio.db"
        url = f"sqlite:///{path}"
        previous, settings.database_url = settings.database_url, url
        try:
            command.upgrade(Config("alembic.ini"), "head")
        finally:
            settings.database_url = previous
        plays = history(path, days)
        meter = Meter()
        engine = make_engine(url, pool_size=4, max_overflow=2)

        # At each checkout: a request's time budget removes the handler when it ends.
        @event.listens_for(engine, "checkout")
        def install(connection, _record, _proxy, meter=meter):
            connection.set_progress_handler(meter.tick, STEP)

        factory = sessionmaker(bind=engine, expire_on_commit=False)
        refresh(factory, NOW)
        # The history was inserted after the migration: the first pass purges its
        # whole journal once. Measures start from the steady state.
        refresh(factory, NOW)
        built[days] = {"factory": factory, "meter": meter, "plays": plays}
    yield built
    for item in built.values():
        item["factory"].kw["bind"].dispose()


def growth(histories, operation):
    """Instructions on the short and on the long history, measured the same way."""
    costs = {}
    for days, item in histories.items():
        with item["meter"].measure() as meter:
            operation(item["factory"], days)
        costs[days] = meter.instructions
    return costs[3], costs[60]
