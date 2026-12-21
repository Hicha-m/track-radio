"""Responses keep the shape the browser relies on, for data and for errors."""

import json
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from app.models import Play, Station
from app.services.prepared_rankings import PERIODS, refresh

from .models import (
    Detail,
    ExplorePage,
    InitialChart,
    NowPlaying,
    PreparedView,
    Revision,
    Version,
)


@pytest.fixture
def history(db):
    stations = [
        Station(name=f"Radio {n}", slug=f"radio-{n}", stream_url="https://example.test")
        for n in range(2)
    ]
    db.add_all(stations)
    db.flush()
    now = datetime.now(UTC)
    for n, (artist, title) in enumerate(
        [("Artist", "Song"), ("Artist", "Song"), (None, "Untitled artist"), ("Other", "Hit")]
    ):
        db.add(
            Play(
                station_id=stations[n % 2].id,
                artist=artist,
                title=title,
                detected_at=now - timedelta(minutes=n + 1),
                last_seen_at=now - timedelta(seconds=n),
                source="json",
                raw_metadata=title,
            )
        )
    db.commit()

    @contextmanager
    def sessions():
        yield db

    refresh(sessions, now)
    return stations


@pytest.mark.parametrize("period", PERIODS)
def test_prepared_view(client, history, period):
    response = client.get("/api/stats/prepared", params={"period": period})
    assert response.status_code == 200
    view = PreparedView.model_validate(response.json())
    assert view.items and view.until >= view.calculated_at - timedelta(seconds=1)
    assert view.since is None if period == "all" else view.since < view.until


def test_prepared_view_for_a_station_selection(client, history):
    ids = ",".join(str(s.id) for s in history)
    for params in ({"station_id": history[0].id}, {"station_ids": ids}):
        response = client.get("/api/stats/prepared", params={"period": "7", **params})
        PreparedView.model_validate(response.json())


def test_home_page_embeds_the_same_contract_as_the_api(client, history):
    page = client.get("/", params={"days": "7"})
    found = re.search(
        r'<script id="chart-initial" type="application/json">(.*?)</script>', page.text, re.S
    )
    assert found, "the home page no longer embeds its ranking"
    embedded = InitialChart.model_validate(json.loads(found.group(1)))
    api = PreparedView.model_validate(client.get("/api/stats/prepared?period=7").json())
    assert embedded.snapshot.items == api.items


def test_now_playing(client, history):
    response = client.get("/api/stations/now-playing")
    assert response.status_code == 200
    playing = NowPlaying.model_validate(response.json())
    assert {item.status for item in playing.items} <= {"current", "last_known"}
    assert all(item.track for item in playing.items)


def test_revisions_and_version(client, history):
    Revision.model_validate(client.get("/api/exclusions/revision").json())
    Version.model_validate(client.get("/api/version").json())


def test_explore_pages(client, history):
    for params in (
        {"view": "plays", "sort": "newest", "page": 1, "page_size": 2},
        {"view": "tracks", "page": 1, "page_size": 50},
    ):
        response = client.get("/api/explore", params=params)
        assert response.status_code == 200
        ExplorePage.model_validate(response.json())


def test_errors_keep_their_shape_and_retry_delay(client, db):
    # No prepared view yet: the browser retries after Retry-After.
    preparing = client.get("/api/stats/prepared", params={"period": "7"})
    assert preparing.status_code == 503
    assert preparing.json() == {"status": "preparing"}
    assert int(preparing.headers["retry-after"]) >= 1
    invalid = client.get("/api/stats/prepared", params={"period": "365"})
    assert invalid.status_code == 422
    Detail.model_validate(invalid.json())
