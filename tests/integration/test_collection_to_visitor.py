"""A broadcast collected from a station reaches the visitor's ranking, the
blacklist hides and restores it, through the real modules and migrated schema."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select

from app.models import Play, RankingChange, Station
from app.services.prepared_rankings import PERIODS, refresh

from .conftest import admin


def station(factory, slug="radio-test"):
    with factory() as db:
        row = Station(
            name="Radio Test",
            slug=slug,
            stream_url="https://radio.example.test/live",
            source_type="json",
            metadata_url="https://radio.example.test/now.json",
            json_artist_path="now.artist",
            json_title_path="now.title",
        )
        db.add(row)
        db.commit()
        db.expunge(row)
        return row


def collect(radio, artist, title):
    """The collector's own code, the station's site answered by a stub."""
    from app import worker

    def site(request):
        if request.url.path == "/now.json":
            body = json.dumps({"now": {"artist": artist, "title": title}}).encode()
            return httpx.Response(200, stream=httpx.ByteStream(body))
        return httpx.Response(404, stream=httpx.ByteStream(b""))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(site)) as client:
            return await worker.collect_station(radio, client)

    return asyncio.run(run())


def titles(client, period="7"):
    response = client.get("/api/stats/prepared", params={"period": period})
    assert response.status_code == 200, response.text
    return [item["title"] for item in response.json()["items"]]


def test_a_collected_song_reaches_every_view_and_the_home_page(stack):
    client, factory = stack["client"], stack["factory"]
    radio = station(factory)
    assert collect(radio, "Integration Artist", "Integration Song")
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(Play)) == 1
        # The trigger journaled the insertion for the preparer.
        assert db.scalar(select(func.sum(RankingChange.delta))) == 1
    refresh(factory, datetime.now(UTC) + timedelta(seconds=1))
    for period in PERIODS:
        assert titles(client, period) == ["Integration Song"]
    home = client.get("/", params={"days": "7"})
    assert home.status_code == 200 and "Integration Song" in home.text
    playing = client.get("/api/stations/now-playing")
    assert playing.status_code == 200
    [item] = playing.json()["items"]
    assert item["status"] == "current" and item["track"]["title"] == "Integration Song"


def test_the_blacklist_hides_then_restores_through_the_admin_api(stack):
    client, factory = stack["client"], stack["factory"]
    radio = station(factory)
    collect(radio, "Artist", "Kept")
    with factory() as db:
        db.add(
            Play(
                station_id=radio.id,
                artist="Artist",
                title="Hidden",
                detected_at=datetime.now(UTC) - timedelta(hours=1),
                last_seen_at=datetime.now(UTC) - timedelta(hours=1),
                source="json",
                raw_metadata="hidden",
            )
        )
        db.commit()
    moment = datetime.now(UTC) + timedelta(seconds=1)
    refresh(factory, moment)
    assert sorted(titles(client)) == ["Hidden", "Kept"]
    with admin(client) as headers:
        hidden = client.post(
            "/api/admin/exclusions", json={"artist": "ARTIST", "title": "hidden"}, headers=headers
        )
        assert hidden.status_code == 200
        # Before the preparer runs, the read already applies the new blacklist.
        assert titles(client) == ["Kept"]
        refresh(factory, moment + timedelta(minutes=1))
        assert titles(client) == ["Kept"]
        restored = client.delete(f"/api/admin/exclusions/{hidden.json()['id']}", headers=headers)
        assert restored.status_code == 200
        refresh(factory, moment + timedelta(minutes=2))
        assert sorted(titles(client)) == ["Hidden", "Kept"]


def test_a_repeated_observation_is_one_broadcast(stack):
    factory = stack["factory"]
    radio = station(factory)
    for _ in range(3):
        collect(radio, "Artist", "Same Song")
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(Play)) == 1


@pytest.mark.parametrize("body", ["{}", "not json", json.dumps({"now": {"title": ""}})])
def test_a_broken_station_answer_records_nothing(stack, body):
    from app import worker

    factory = stack["factory"]
    radio = station(factory)

    def site(request):
        return httpx.Response(200, stream=httpx.ByteStream(body.encode()))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(site)) as client:
            try:
                return await worker.collect_station(radio, client)
            except Exception:  # noqa: BLE001 - the worker counts it as a failure
                return False

    assert not asyncio.run(run())
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(Play)) == 0
