"""Random, invalid and extreme query strings: the API answers, never with a 500."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.models import Play, Station
from app.services.prepared_rankings import refresh

ACCEPTED = {200, 307, 400, 404, 422, 429, 503}
VALUES = st.one_of(
    st.text(max_size=30),
    st.integers(-(2**70), 2**70).map(str),
    st.sampled_from(
        ["", "0", "-1", "1e309", "NaN", "null", "[]", "{}", "' OR 1=1 --", "%00", "../../etc"]
    ),
    st.lists(st.fixed_dictionaries({"title": st.text(max_size=10)}), max_size=3).map(json.dumps),
)
ROUTES = {
    "/api/stats/prepared": ["period", "limit", "exclusions", "station_id", "station_ids"],
    "/api/stats/top": ["since", "until", "limit", "exclusions", "station_id", "station_ids"],
    "/api/explore": [
        "q",
        "artist",
        "title",
        "view",
        "sort",
        "page",
        "page_size",
        "since",
        "until",
        "station_id",
        "min_plays",
        "genre",
        "exclusions",
        "track_id",
    ],
    "/api/plays": ["station_id", "since", "until", "limit", "exclusions"],
    "/api/stations/now-playing": ["station_id", "exclusions"],
    "/": ["days", "station_id", "station_ids"],
    "/recherche": ["station_id"],
}


@pytest.fixture
def data(db):
    radio = Station(name="Radio", slug="radio", stream_url="https://example.test")
    db.add(radio)
    db.flush()
    now = datetime.now(UTC)
    db.add(
        Play(
            station_id=radio.id,
            artist="Artist",
            title="Song",
            detected_at=now - timedelta(minutes=1),
            last_seen_at=now,
            source="json",
            raw_metadata="song",
        )
    )
    db.commit()

    @contextmanager
    def sessions():
        yield db

    refresh(sessions, now)


@pytest.mark.parametrize("route", ROUTES)
def test_query_strings(client, data, route):
    @given(st.dictionaries(st.sampled_from(ROUTES[route]), VALUES, max_size=5))
    def check(params):
        response = client.get(f"{route}?{urlencode(params)}")
        assert response.status_code in ACCEPTED, (route, params, response.status_code)
        if response.status_code in (429, 503):
            assert response.headers.get("retry-after")

    check()


# Printable keys only: an HTTP client refuses control characters in a URL.
@given(
    st.text(
        st.characters(min_codepoint=32, blacklist_characters="/?#%"), min_size=1, max_size=80
    ).filter(lambda key: key.strip(".") and key.isprintable())
)
def test_catalogue_keys(client, key):
    for suffix in ("", "/preview", "/youtube"):
        response = client.get(f"/api/catalog/{key}{suffix}", follow_redirects=False)
        assert response.status_code in ACCEPTED | {401, 403, 405}, (key, suffix)


@pytest.mark.regression
@pytest.mark.parametrize("route", ["/api/stats/prepared", "/api/plays", "/", "/recherche"])
def test_station_ids_beyond_64_bits_are_invalid_input(client, data, route):
    """Found by fuzzing: SQLite raised OverflowError, the API answered 500."""
    response = client.get(route, params={"station_id": str(2**63)})
    assert response.status_code == 422


@pytest.mark.regression
def test_invalid_exclusions_are_refused_with_a_serializable_error(client, data):
    """Found by fuzzing: '1e309' put an infinite float in the 422 body, then a 500."""
    import json as decoder

    for value in ("1e309", "-1e309", "NaN", "[1e309]"):
        response = client.get("/api/stations/now-playing", params={"exclusions": value})
        assert response.status_code == 422
        decoder.loads(response.text)  # Valid JSON: no Infinity or NaN in the error.
