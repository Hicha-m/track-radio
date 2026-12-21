"""Readers keep answering while another process writes, and the event loop stays
free while a request waits for SQLite's write lock (incident of December 2026)."""

import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr

from app.models import Play, Station
from app.services.prepared_rankings import read, refresh
from app.services.track_identity import identity

pytestmark = pytest.mark.regression


def seed(factory):
    with factory() as db:
        radio = Station(name="Radio", slug="radio", stream_url="https://example.test")
        db.add(radio)
        db.flush()
        now = datetime.now(UTC)
        db.add(
            Play(
                station_id=radio.id,
                artist="Artist",
                title="Song",
                detected_at=now - timedelta(minutes=2),
                last_seen_at=now,
                source="json",
                raw_metadata="song",
            )
        )
        db.commit()
    refresh(factory, datetime.now(UTC))


class WriteLock:
    """Another process holding SQLite's write lock, as the collector or a backup does."""

    def __init__(self, factory, seconds):
        self.path = factory.kw["bind"].url.database
        self.seconds, self.started = seconds, threading.Event()

    def __enter__(self):
        def hold():
            connection = sqlite3.connect(self.path, isolation_level=None)
            connection.execute("BEGIN IMMEDIATE")
            self.started.set()
            time.sleep(self.seconds)
            connection.execute("ROLLBACK")
            connection.close()

        self.thread = threading.Thread(target=hold)
        self.thread.start()
        assert self.started.wait(5)
        return self

    def __exit__(self, *args):
        self.thread.join()


def timed(call):
    started = time.monotonic()
    response = call()
    return response, time.monotonic() - started


def test_reads_do_not_wait_for_a_writer(stack):
    client, factory = stack["client"], stack["factory"]
    seed(factory)
    with WriteLock(factory, 3):
        for path in (
            "/api/version",
            "/health",
            "/?days=7",
            "/api/stats/prepared?period=7",
            "/api/stations/now-playing",
            "/api/exclusions/revision",
        ):
            response, elapsed = timed(lambda path=path: client.get(path))
            assert response.status_code == 200, path
            assert elapsed < 1, f"{path} waited {elapsed:.1f} s for the writer"


def test_a_request_waiting_for_the_lock_does_not_freeze_the_others(stack, monkeypatch):
    from app.config import settings
    from app.services import youtube

    client, factory = stack["client"], stack["factory"]
    seed(factory)
    monkeypatch.setattr(settings, "youtube_api_key", SecretStr("test-only-key"))

    async def search(artist, title):
        return {"status": "not_found", "candidates": []}

    monkeypatch.setattr(youtube, "search_remote", search)
    key = identity("Artist", "Song")
    waiting = {}
    with WriteLock(factory, 3):
        # This request writes (queue and quota) and waits for the lock.
        worker = threading.Thread(
            target=lambda: waiting.setdefault("response", client.get(f"/api/catalog/{key}/youtube"))
        )
        worker.start()
        time.sleep(0.3)
        for _ in range(5):
            response, elapsed = timed(lambda: client.get("/api/version"))
            assert response.status_code == 200 and elapsed < 0.5, elapsed
        worker.join()
    assert waiting["response"].status_code == 200


def test_the_preparer_waits_for_a_writer_then_publishes(stack):
    factory = stack["factory"]
    seed(factory)
    with factory() as db:
        before = read(db, "1", 10)["calculated_at"]
    later = datetime.now(UTC) + timedelta(minutes=1)
    with WriteLock(factory, 2):
        assert refresh(factory, later) == []
    with factory() as db:
        result = read(db, "1", 10)
    assert result["calculated_at"] > before
    assert [item["title"] for item in result["items"]] == ["Song"]
