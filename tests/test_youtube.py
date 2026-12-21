import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from app.config import settings
from app.models import GlobalExclusion, TrackMetadata, YouTubeMatch
from app.services import youtube
from app.services.exclusions import exclusion_id, normalized_pair
from app.services.track_identity import identity


@pytest.fixture(autouse=True)
def video_state(monkeypatch):
    monkeypatch.setattr(settings, "youtube_api_key", SecretStr("private-test-only-key"))


def test_verified_video_cache_versions_and_quota(monkeypatch, db):
    requests = []
    original = httpx.AsyncClient

    def response(request):
        requests.append(request)
        assert "private-test-only-key" not in str(request.url)
        assert request.headers["X-Goog-Api-Key"] == "private-test-only-key"
        if request.url.path.endswith("search"):
            return httpx.Response(200, json={"items": [{"id": {"videoId": "abcdefghijk"}}]})
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "abcdefghijk",
                        "snippet": {
                            "title": "Artist - Song (Official Video)",
                            "channelTitle": "ArtistVEVO",
                        },
                        "status": {"embeddable": True, "privacyStatus": "public"},
                    }
                ]
            },
        )

    monkeypatch.setattr(
        youtube.httpx,
        "AsyncClient",
        lambda **kw: original(**kw, transport=httpx.MockTransport(response)),
    )
    monkeypatch.setattr(settings, "youtube_searches_per_day", 1)
    result = asyncio.run(youtube.discover("Artist", "Song", db))
    assert result["status"] == "matched"
    assert result["candidates"][0]["id"] == "abcdefghijk"
    assert asyncio.run(youtube.discover("ARTIST", "SONG", db)) == result
    assert len(requests) == 2
    with pytest.raises(HTTPException) as error:
        asyncio.run(youtube.discover("Other", "Song", db))
    assert error.value.status_code == 429
    assert (
        youtube.candidate_score(
            "Artist", "Song", {"title": "Artist Song cover", "channelTitle": "Artist"}
        )
        is None
    )


def test_unknown_artist_ambiguous_regions_errors_and_missing_configuration(monkeypatch, db):
    original = httpx.AsyncClient
    mode = ["ambiguous"]

    def response(request):
        if mode[0] == "error":
            return httpx.Response(403, json={"error": {"message": "private-test-only-key"}})
        if request.url.path.endswith("search"):
            return httpx.Response(
                200,
                json={"items": [{"id": {"videoId": v}} for v in ("abcdefghijk", "ABCDEFGHIJK")]},
            )
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": v,
                        "snippet": {"title": "Artist Song", "channelTitle": "Artist"},
                        "status": {"embeddable": True, "privacyStatus": "public"},
                        "contentDetails": {
                            "regionRestriction": {"blocked": ["FR"] if mode[0] == "blocked" else []}
                        },
                    }
                    for v in ("abcdefghijk", "ABCDEFGHIJK")
                ]
            },
        )

    monkeypatch.setattr(
        youtube.httpx,
        "AsyncClient",
        lambda **kw: original(**kw, transport=httpx.MockTransport(response)),
    )
    assert asyncio.run(youtube.discover("Artist", "Song", db))["status"] == "ambiguous"
    db.query(YouTubeMatch).delete()
    db.commit()
    mode[0] = "blocked"
    assert asyncio.run(youtube.discover("Artist", "Song", db))["status"] == "not_found"
    db.query(YouTubeMatch).delete()
    db.commit()
    mode[0] = "error"
    with pytest.raises(HTTPException) as error:
        asyncio.run(youtube.discover("Artist", "Song", db))
    assert error.value.status_code == 503 and "private-test-only-key" not in error.value.detail
    monkeypatch.setattr(settings, "youtube_api_key", SecretStr(""))
    with pytest.raises(HTTPException) as error:
        asyncio.run(youtube.discover("Artist", "Song", db))
    assert error.value.status_code == 503


def test_artist_channel_outranks_official_claim_and_different_versions_are_rejected():
    official = youtube.candidate_score(
        "Artist", "Song", {"title": "Artist Song", "channelTitle": "Artist - Topic"}
    )
    claimed = youtube.candidate_score(
        "Artist", "Song", {"title": "Artist Song Official Video", "channelTitle": "Uploader"}
    )
    assert official > claimed
    for variant in ("rehearsal", "loop", "slowed", "concert"):
        assert (
            youtube.candidate_score(
                "Artist", "Song", {"title": f"Artist Song {variant}", "channelTitle": "Artist"}
            )
            is None
        )


def test_endpoint_respects_exclusions_before_external_search(db, client, monkeypatch):
    key = identity("Artist", "Song")
    db.add(TrackMetadata(id=key, artist="Artist", title="Song"))
    db.commit()
    calls = []

    async def discover(artist, title, db, key):
        calls.append((artist, title))
        return {"status": "not_found", "candidates": []}

    monkeypatch.setattr(youtube, "discover", discover)
    assert client.get(f"/api/catalog/{key}/youtube").status_code == 200
    assert calls == [("Artist", "Song")]
    hidden = json.dumps([{"artist": "Artist", "title": "Song"}])
    assert (
        client.get(f"/api/catalog/{key}/youtube", params={"exclusions": hidden}).status_code == 404
    )
    artist, title = normalized_pair("Artist", "Song")
    db.add(
        GlobalExclusion(
            id=exclusion_id("Artist", "Song"),
            artist="Artist",
            title="Song",
            artist_normalized=artist,
            title_normalized=title,
        )
    )
    db.commit()
    assert client.get(f"/api/catalog/{key}/youtube").status_code == 404
    assert len(calls) == 1
    assert client.get("/api/catalog/unknown/youtube").status_code == 404


@pytest.mark.regression
@pytest.mark.sanity
def test_public_media_routes_never_query_sqlite_on_the_event_loop(db, client, monkeypatch):
    """A query waiting for SQLite's write lock must not freeze every other request."""
    from fastapi.responses import RedirectResponse
    from sqlalchemy import event

    from app import catalog_api

    key = identity("Artist", "Song")
    db.add(
        TrackMetadata(
            id=key, artist="Artist", title="Song", selected={"provider": "x", "provider_id": "1"}
        )
    )
    db.commit()
    on_loop = []

    def record(*_args):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        on_loop.append(True)

    async def provider(selected):
        return RedirectResponse("https://example.test/preview.wav")

    async def search(artist, title):
        return {"status": "not_found", "candidates": []}

    monkeypatch.setattr(catalog_api, "recording_preview", provider)
    monkeypatch.setattr(youtube, "search_remote", search)
    event.listen(db.get_bind(), "before_cursor_execute", record)
    try:
        # Claim, quota, search and storage, then the stored answer.
        assert client.get(f"/api/catalog/{key}/youtube").json()["status"] == "not_found"
        assert client.get(f"/api/catalog/{key}/youtube").status_code == 200
        assert client.get(f"/api/catalog/{key}/preview", follow_redirects=False).status_code in {
            302,
            307,
        }
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", record)
    assert db.get(YouTubeMatch, key) is not None
    assert on_loop == []
