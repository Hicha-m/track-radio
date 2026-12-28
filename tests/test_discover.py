"""New pages and the reads behind them: what climbs, what is new, where a song plays."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.models import Play, Station
from app.services.track_identity import identity
from tests.support import admin

NOW = datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def play(db, station, title, count, days_ago):
    for index in range(count):
        at = NOW - timedelta(days=days_ago, minutes=5 * index + 1)
        db.add(
            Play(
                station_id=station.id,
                artist="Artist",
                title=title,
                raw_metadata=title,
                source="icy",
                detected_at=at,
                last_seen_at=at,
            )
        )


@pytest.fixture
def stations(db):
    rows = [
        Station(name=name, slug=slug, stream_url=f"https://example.test/{slug}")
        for name, slug in (("Alpha", "alpha"), ("Beta", "beta"), ("Skyrock 2", "skyrock-2"))
    ]
    db.add_all(rows)
    db.commit()
    alpha, beta, local = rows
    # Last week: One, Two, Three, Four, Climber. This week the climber leads.
    for plays, title in enumerate(("Climber", "Four", "Three", "Two", "One"), 1):
        play(db, alpha, title, plays, 10)
    play(db, alpha, "Climber", 9, 1)
    play(db, alpha, "One", 5, 1)
    play(db, beta, "One", 2, 1)
    play(db, beta, "Fresh", 1, 1)
    # A local antenna alone never makes a song climb.
    play(db, local, "Two", 40, 1)
    play(db, alpha, "Old", 1, 40)
    db.commit()
    return rows


def titles(items):
    return [item["title"] for item in items]


def hidden(title):
    return json.dumps([{"artist": "Artist", "title": title}])


def test_home_lists_climbing_and_new_songs(client, stations):
    data = client.get("/api/discover/home").json()
    assert titles(data["rising"]) == ["Climber"]
    climber = data["rising"][0]
    assert (climber["previous"], climber["rank"], climber["places"]) == (5, 1, 4)
    assert titles(data["fresh"])[-1] == "Fresh"
    assert (
        client.get("/api/discover/home", params={"exclusions": hidden("Climber")}).json()["rising"]
        == []
    )


def test_new_songs_wait_for_enough_history(client, db):
    station = Station(name="Alpha", slug="alpha", stream_url="https://example.test/alpha")
    db.add(station)
    db.commit()
    play(db, station, "First", 3, 1)
    db.commit()
    assert client.get("/api/discover/home").json() == {"rising": [], "fresh": []}


def test_movement_gives_the_previous_ranks(client, stations):
    ranks = client.get("/api/discover/movement", params={"period": "7"}).json()
    assert ranks["ranks"][identity("Artist", "One")] == 1
    assert ranks["ranks"][identity("Artist", "Climber")] == 5
    assert ranks["kept"] is None
    without = client.get(
        "/api/discover/movement", params={"period": "7", "exclusions": hidden("One")}
    ).json()
    assert identity("Artist", "One") not in without["ranks"]
    assert without["ranks"][identity("Artist", "Two")] == 1
    only = client.get("/api/discover/movement", params={"station_ids": str(stations[1].id)}).json()
    assert only["ranks"] == {}
    assert client.get("/api/discover/movement", params={"station_ids": "x"}).status_code == 422


def test_track_station_and_last_play(client, stations):
    key = identity("Artist", "One")
    track = client.get("/api/discover/track", params={"track_id": key}).json()
    assert len(track["days"]) == 14
    assert sum(day["plays"] for day in track["days"]) == 12
    assert [(s["name"], s["plays"]) for s in track["stations"]] == [("Alpha", 5), ("Beta", 2)]
    station = client.get(
        "/api/discover/station", params={"station_id": stations[0].id, "exclusions": hidden("One")}
    ).json()
    assert (station["plays"], station["unique_tracks"]) == (9, 1)
    assert titles(station["top"]) == ["Climber"]
    assert client.get("/api/discover/station", params={"station_id": 999}).status_code == 404
    last = client.get("/api/discover/last", params={"tracks": key}).json()["items"]
    assert last[key]["station_name"] in {"Alpha", "Beta"}
    assert (
        client.get(
            "/api/discover/last", params={"tracks": key, "exclusions": hidden("One")}
        ).json()["items"]
        == {}
    )
    assert client.get("/api/discover/last", params={"tracks": "nope"}).status_code == 422


def test_compare_two_stations(client, stations):
    pair = {"station_a": stations[0].id, "station_b": stations[1].id}
    data = client.get("/api/discover/compare", params=pair).json()
    assert (data["shared"], data["total_a"], data["total_b"]) == (1, 2, 2)
    assert (data["common"][0]["plays_a"], data["common"][0]["plays_b"]) == (5, 2)
    assert titles(data["only_a"]) == ["Climber"] and titles(data["only_b"]) == ["Fresh"]
    same = {"station_a": stations[0].id, "station_b": stations[0].id}
    assert client.get("/api/discover/compare", params=same).status_code == 422


def test_an_answer_never_outlives_a_global_exclusion(client, stations):
    assert titles(client.get("/api/discover/home").json()["rising"]) == ["Climber"]
    client.base_url = "https://testserver"
    with admin(client) as headers:
        assert (
            client.post(
                "/api/admin/exclusions",
                json={"artist": "Artist", "title": "Climber"},
                headers=headers,
            ).status_code
            == 200
        )
    assert client.get("/api/discover/home").json()["rising"] == []


def test_new_pages_and_old_links(client, stations):
    for path in ("/", "/classement", "/radios", "/ma-musique", "/comparer", "/recherche"):
        page = client.get(path)
        assert page.status_code == 200, path
        # The security policy refuses inline styles and data: images.
        assert " style=" not in page.text and "data:image" not in page.text, path
    page = client.get("/radio", params={"station_id": stations[0].id}).text
    assert "<h1" in page and "Alpha" in page
    assert client.get("/radio", follow_redirects=False).headers["location"] == "/radios"
    old = client.get("/?station_ids=1,2&days=30", follow_redirects=False)
    assert (old.status_code, old.headers["location"]) == (
        307,
        "/classement?station_ids=1,2&days=30",
    )
    # Local Skyrock antennas are counted once by default.
    chart = client.get("/classement").text
    assert f'data-stations="{stations[0].id},{stations[1].id}"' in chart
    review = client.get("/admin/musique", follow_redirects=False)
    assert review.headers["location"] == "/admin?next=/admin/musique"


def test_an_expired_answer_is_served_while_the_next_one_is_computed(client, db, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    from app import discover_api

    class Now:
        """Runs the background refresh at once."""

        def __init__(self, target, args, daemon):
            self.run = lambda: target(*args)

        def start(self):
            self.run()

    monkeypatch.setattr(discover_api, "Thread", Now)
    monkeypatch.setattr(discover_api, "heavy_sessions", lambda: sessionmaker(bind=db.get_bind()))
    results = iter(("first", "second", "third"))

    def read():
        return discover_api.remembered(db, "test", (), 0, lambda session: next(results))

    assert [read(), read(), read()] == ["first", "first", "second"]
    assert not discover_api._refreshing
