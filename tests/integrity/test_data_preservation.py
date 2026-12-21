"""Migrations, backups, exports and archiving neither lose nor alter data.

Table contents are compared by checksum, and SQLite's own integrity and foreign
key checks must pass on every database they produce."""

import gzip
import json
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import make_engine
from app.models import GlobalExclusion, Play, Station
from app.services.catalog import ensure_entry
from app.services.exclusions import exclusion_id, normalized_pair
from app.services.prepared_rankings import PERIODS, read, refresh

from .checksums import checksums, healthy

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime.now(UTC).replace(microsecond=0)
# Tables holding what users and the collector produced; the others are derived.
SOURCE = ["global_exclusions", "plays", "stations", "track_metadata"]


def populate(factory, old_days=0):
    with factory() as db:
        stations = [
            Station(name=f"Radio {n}", slug=f"radio-{n}", stream_url="https://example.test")
            for n in range(3)
        ]
        db.add_all(stations)
        db.flush()
        for n in range(300):
            artist, title = f"Artist {n % 7}", f"Title {n % 23} ’é"
            at = NOW - timedelta(hours=n * 3 + old_days * 24 * (n % 2))
            db.add(
                Play(
                    station_id=stations[n % 3].id,
                    artist=artist if n % 11 else None,
                    title=title,
                    detected_at=at,
                    last_seen_at=at,
                    source="json",
                    raw_metadata=f"{artist} - {title}",
                )
            )
            ensure_entry(db, artist, title)
        artist, title = normalized_pair("Artist 1", "Title 1 ’é")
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


def views(factory):
    @contextmanager
    def sessions():
        with factory() as db:
            yield db

    from app.services import prepared_rankings

    prepared_rankings._results.clear()
    with factory() as db:
        return {period: read(db, period, 100, now=NOW)["items"] for period in PERIODS}


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "radio.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{path}")
    return path


def migrate(revision="head"):
    command.upgrade(Config(str(ROOT / "alembic.ini")), revision)


def test_migrating_through_the_ranking_changes_keeps_data_and_views(database):
    """From 0020 (hourly counters, last version before the journal) to head."""
    migrate("0020")
    engine = make_engine(f"sqlite:///{database}")
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    populate(factory)
    before = checksums(database, SOURCE)
    engine.dispose()
    migrate("head")
    healthy(database)
    assert checksums(database, SOURCE) == before
    engine = make_engine(f"sqlite:///{database}")
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    refresh(factory, NOW)
    first = views(factory)
    assert all(first.values())
    engine.dispose()
    # Down to 0020 and up again: nothing lost, same views.
    command.downgrade(Config(str(ROOT / "alembic.ini")), "0020")
    healthy(database)
    assert checksums(database, SOURCE) == before
    migrate("head")
    engine = make_engine(f"sqlite:///{database}")
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    refresh(factory, NOW)
    assert views(factory) == first
    engine.dispose()


def test_a_backup_is_identical_to_its_source_even_with_pending_wal(database, tmp_path):
    migrate()
    engine = make_engine(f"sqlite:///{database}")
    populate(sessionmaker(bind=engine, expire_on_commit=False))
    # Keep the last writes in the WAL: the backup must include them.
    writer = sqlite3.connect(database)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("UPDATE stations SET name = name || ' (wal)'")
    writer.commit()
    target = tmp_path / "backup.sqlite"
    subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "backup_sqlite.py"), str(database), str(target)],
        check=True,
        capture_output=True,
    )
    writer.close()
    healthy(target)
    assert checksums(target) == checksums(database)
    engine.dispose()


def test_export_then_import_into_an_empty_database_restores_every_row(database, tmp_path):
    from scripts import transfer

    migrate()
    engine = make_engine(f"sqlite:///{database}")
    populate(sessionmaker(bind=engine, expire_on_commit=False))
    archive = tmp_path / "export.gz"
    original = checksums(database, SOURCE)
    previous = transfer.engine
    try:
        transfer.engine = engine
        transfer.export_data(archive)
        fresh = tmp_path / "fresh.db"
        settings.database_url = f"sqlite:///{fresh}"
        migrate()
        restored = make_engine(f"sqlite:///{fresh}")
        transfer.engine = restored
        transfer.import_data(archive)
        restored.dispose()
    finally:
        transfer.engine = previous
    healthy(fresh)
    assert checksums(fresh, SOURCE) == original
    engine.dispose()


def test_archiving_moves_every_old_play_to_the_archive_exactly_once(
    database, tmp_path, monkeypatch
):
    from app.services import maintenance

    migrate()
    engine = make_engine(f"sqlite:///{database}")
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    populate(factory, old_days=400)
    with factory() as db:
        everything = {p.id: (p.artist, p.title) for p in db.query(Play)}
    monkeypatch.setattr(settings, "archive_directory", str(tmp_path / "archives"))
    monkeypatch.setattr(maintenance, "SessionLocal", factory)
    maintenance.archive_old_plays()
    archived = {}
    for path in (tmp_path / "archives").glob("*.jsonl.gz"):
        with gzip.open(path, "rt") as source:
            for line in source:
                row = json.loads(line)
                assert row["id"] not in archived
                archived[row["id"]] = (row["artist"], row["title"])
    with factory() as db:
        remaining = {p.id: (p.artist, p.title) for p in db.query(Play)}
    assert archived and remaining
    assert not set(archived) & set(remaining)
    assert {**archived, **remaining} == everything
    healthy(database)
    # The whole-history ranking follows the archive, through the journal.
    refresh(factory, NOW)
    refresh(factory, NOW + timedelta(minutes=1))
    total = sum(item["plays"] for item in views(factory)["all"])
    assert total <= len(remaining)
    engine.dispose()
