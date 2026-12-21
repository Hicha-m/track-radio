import asyncio
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.artwork_api import discover_image, image_from_html
from app.models import Station


def test_waiting_for_artwork_database_does_not_block_other_requests():
    from app.artwork_api import router
    from app.database import get_db

    started, release, finished = Event(), Event(), Event()

    class WaitingDatabase:
        def get(self, model, station_id):
            started.set()
            release.wait(2)
            finished.set()
            return SimpleNamespace(slug="nrj", website_url=None, metadata_url=None)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = WaitingDatabase

    @app.get("/heartbeat")
    async def heartbeat():
        return {"ok": True}

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test"
        ) as client:
            artwork = asyncio.create_task(client.get("/api/stations/1/artwork"))
            try:
                assert await asyncio.to_thread(started.wait, 2)
                assert (await client.get("/heartbeat")).status_code == 200
                assert not finished.is_set()
            finally:
                release.set()
                response = await artwork
            assert response.status_code == 307

    asyncio.run(run())


def test_official_artwork_resolves_relative_url_and_rejects_private_destination():
    assert (
        image_from_html(
            '<meta property="og:image" content="/logo.jpg">', "https://radio.example/live"
        )
        == "https://radio.example/logo.jpg"
    )
    assert (
        image_from_html(
            '<meta property="og:image" content="https://127.0.0.1/private">'
            '<link rel="icon" href="/icon.png">',
            "https://radio.example/",
        )
        == "https://radio.example/icon.png"
    )
    assert (
        image_from_html(
            '<meta property="og:image" content="javascript:alert(1)">', "https://radio.example/"
        )
        is None
    )


def test_artwork_ignores_json_and_limits_page_download():
    async def run():
        for content_type, body, expected in [
            ("application/json", '{"image": "https://radio.example/wrong.jpg"}', None),
            (
                "text/html",
                " " * (256 * 1024) + '<meta property="og:image" content="/late.jpg">',
                None,
            ),
            (
                "text/html",
                '<meta property="og:image" content="/logo.jpg">',
                "https://radio.example/logo.jpg",
            ),
        ]:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request, body=body, content_type=content_type: httpx.Response(
                        200, text=body, headers={"content-type": content_type}
                    )
                )
            ) as client:
                assert await discover_image(client, "https://radio.example/") == expected

    asyncio.run(run())


def factory_for(db):
    from contextlib import contextmanager

    @contextmanager
    def factory():
        yield db

    return factory


def test_request_never_fetches_the_site_and_serves_the_worker_result(client, db, monkeypatch):
    from datetime import UTC, datetime

    from app.services import station_artwork

    calls = []

    async def discover(client, site):
        calls.append(site)
        return "https://radio.example/logo.jpg"

    monkeypatch.setattr(station_artwork, "discover_image", discover)
    station = Station(
        name="Test",
        slug="test",
        stream_url="https://radio.example/live",
        website_url="https://radio.example/",
    )
    db.add(station)
    db.commit()
    missing = client.get(f"/api/stations/{station.id}/artwork", follow_redirects=False)
    assert missing.status_code == 404
    assert missing.headers["cache-control"] == "public, max-age=300"
    assert calls == []

    now = datetime(2026, 12, 1, tzinfo=UTC)
    assert asyncio.run(station_artwork.refresh(factory_for(db), client=object(), now=now)) == 1
    # Answers are kept 5 minutes, as browsers keep the 404: still missing here.
    from app import artwork_api

    assert client.get(f"/api/stations/{station.id}/artwork").status_code == 404
    artwork_api._answers.clear()  # Five minutes later.
    for _ in range(2):
        response = client.get(f"/api/stations/{station.id}/artwork", follow_redirects=False)
        assert response.status_code == 307
        assert response.headers["location"] == "https://radio.example/logo.jpg"
    assert calls == ["https://radio.example/"]
    # Fresh result: nothing is fetched again before it expires.
    assert asyncio.run(station_artwork.refresh(factory_for(db), client=object(), now=now)) == 0

    station.website_url = None
    db.commit()
    artwork_api._answers.clear()
    assert client.get(f"/api/stations/{station.id}/artwork").status_code == 404
    assert client.get("/api/stations/999/artwork").status_code == 404


def test_worker_retries_missing_images_and_rechecks_changed_sites(db, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from app.models import StationArtwork
    from app.services import station_artwork

    answers = iter([None, "https://radio.example/new.jpg", "https://other.example/logo.png"])

    async def discover(client, site):
        return next(answers)

    monkeypatch.setattr(station_artwork, "discover_image", discover)
    station = Station(
        name="Test",
        slug="test",
        stream_url="https://radio.example/live",
        website_url="https://radio.example/",
    )
    directory = Station(name="NRJ", slug="nrj", stream_url="https://nrj.example/live")
    db.add_all([station, directory])
    db.commit()
    factory, start = factory_for(db), datetime(2026, 12, 1, tzinfo=UTC)

    def run(at):
        return asyncio.run(station_artwork.refresh(factory, client=object(), now=at))

    assert run(start) == 1
    assert db.get(StationArtwork, station.id).image_url is None
    assert run(start + timedelta(hours=5)) == 0
    assert run(start + timedelta(hours=7)) == 1
    assert db.get(StationArtwork, station.id).image_url == "https://radio.example/new.jpg"
    station.website_url = "https://other.example/"
    db.commit()
    assert run(start + timedelta(hours=8)) == 1
    assert db.get(StationArtwork, station.id).image_url == "https://other.example/logo.png"


@pytest.mark.regression
def test_a_home_page_burst_reads_each_station_image_once(client, db):
    """Spike test: eight images per page made the pool refuse requests (503)."""
    from sqlalchemy import event

    from app.models import Station

    stations = [
        Station(name=f"Radio {n}", slug=f"burst-{n}", stream_url="https://example.test")
        for n in range(8)
    ]
    db.add_all(stations)
    db.commit()
    statements = []

    def capture(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(db.get_bind(), "before_cursor_execute", capture)
    try:
        for _ in range(20):  # Twenty visitors.
            for station in stations:
                client.get(f"/api/stations/{station.id}/artwork", follow_redirects=False)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", capture)
    assert len(statements) <= 8 * 2
