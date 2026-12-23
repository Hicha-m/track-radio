import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from app.services import free_media as media

TRACK = "https://open.spotify.com/track/4cSHMHSTRhetAtT1iDP2zO"
IMAGE = "https://i.scdn.co/image/ab67616d0000b273" + "a" * 32
THUMB = "https://image-cdn-fa.spotifycdn.com/image/ab67616d00001e02" + "a" * 32
VIDEO = {"id": "aaaaaaaaaaa", "title": "Artist - Song (Official Video)", "channel": "Artist"}


def page(artist="Artist", title="Song", album="Album", image=IMAGE):
    return f'''<head><meta property="og:title" content="{title}">
<meta property="og:description" content="{artist} · {album} · Song · 2026">
<meta property="og:image" content="{image}"></head>'''


def test_only_canonical_spotify_tracks_and_images_are_allowed():
    assert media.spotify_track(TRACK + "?si=ignored") == TRACK
    assert media.spotify_track(TRACK.replace("/track/", "/intl-fr/track/")) == TRACK
    for url in [
        "https://example.com/track/" + "a" * 22,
        TRACK.replace("https:", "http:"),
        TRACK.replace("open.spotify.com", "open.spotify.com@127.0.0.1"),
        TRACK + "/extra",
        TRACK.replace("/track/", "/album/"),
        TRACK.replace("open.spotify.com", "open.spotify.com:444"),
    ]:
        assert media.spotify_track(url) is None
    assert media.spotify_image(IMAGE) == IMAGE
    assert media.spotify_image(THUMB) == THUMB
    for url in [
        IMAGE.replace("i.scdn.co", "127.0.0.1"),
        IMAGE.replace("https:", "http:"),
        IMAGE.replace("/image/", "/redirect/"),
        IMAGE.replace("i.scdn.co", "i.scdn.co.evil.example"),
    ]:
        assert media.spotify_image(url) is None


@pytest.mark.parametrize(
    "artist,title,album,thumbnail,accepted",
    [
        ("Artist", "Song", "Album", THUMB, True),
        ("Other artist", "Song", "Album", THUMB, False),
        ("Artist", "Song (Live)", "Album", THUMB, False),
        ("Artist", "Song", "Compilation", THUMB, False),
        ("Artist", "Song", "Album", THUMB[:-1] + "b", False),
    ],
)
def test_spotify_checks_page_identity_album_and_oembed(artist, title, album, thumbnail, accepted):
    def respond(request):
        if request.url.path == "/oembed":
            return httpx.Response(200, json={"title": "Song", "thumbnail_url": thumbnail})
        return httpx.Response(
            200, text=page(artist, title, album), headers={"content-type": "text/html"}
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await media.spotify_cover(client, "Artist", "Song", {"album": "Album"}, TRACK)

    result = asyncio.run(run())
    assert bool(result) is accepted
    if result:
        assert result == {"url": IMAGE, "source": "ddgs_spotify", "page": TRACK, "album": "Album"}


def test_search_snippet_is_not_enough_and_next_spotify_result_is_checked(monkeypatch):
    urls = [TRACK, TRACK.replace("4cSHMHSTRhetAtT1iDP2zO", "b" * 22)]

    async def tool(kind, query):
        assert kind == "web" and query.endswith("site:open.spotify.com/track")
        return [{"url": "https://127.0.0.1/secret"}, *({"url": url} for url in urls)]

    calls = []

    def respond(request):
        calls.append(str(request.url))
        if request.url.path == "/oembed":
            return httpx.Response(200, json={"title": "Song", "thumbnail_url": THUMB})
        return httpx.Response(
            200,
            text=page(artist="Wrong" if str(request.url) == TRACK else "Artist"),
            headers={"content-type": "text/html"},
        )

    monkeypatch.setattr(media, "run_tool", tool)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await media.Lookup(client, None).cover("Artist", "Song", {})

    result = asyncio.run(run())
    assert result["cover"]["page"] == urls[1]
    assert len(calls) == 3 and all("127.0.0.1" not in call for call in calls)


def test_youtube_rejects_extra_version_and_requires_verified_official_channel(monkeypatch):
    async def tool(*args):
        return [
            VIDEO,
            {"id": "bbbbbbbbbbb", "title": "Artist - Song Part Two", "channel": "Artist"},
            {"id": "ccccccccccc", "title": "Artist - Song (Official Video)", "channel": "Uploader"},
        ]

    verified = []

    async def verify(artist, title, url):
        verified.append(url)
        return VIDEO

    monkeypatch.setattr(media, "run_tool", tool)
    monkeypatch.setattr(media, "verify_link", verify)
    result = asyncio.run(media.Lookup(None, None).youtube("Artist", "Song"))
    assert result["video"] == {**VIDEO, "source": "yt_dlp_oembed"}
    assert verified == ["https://youtu.be/aaaaaaaaaaa"]


def test_tied_official_candidates_stay_ambiguous(monkeypatch):
    rows = [VIDEO, {**VIDEO, "id": "bbbbbbbbbbb"}]

    async def tool(*args):
        return rows

    async def verify(artist, title, url):
        return next(row for row in rows if url.endswith(row["id"]))

    monkeypatch.setattr(media, "run_tool", tool)
    monkeypatch.setattr(media, "verify_link", verify)
    result = asyncio.run(media.Lookup(None, None).youtube("Artist", "Song"))
    assert result["status"] == "ambiguous" and result["video"] is None


def test_oembed_cannot_change_the_verified_version(monkeypatch):
    async def tool(*args):
        return [VIDEO]

    async def verify(*args):
        return {**VIDEO, "title": "Artist - Song (Extended)"}

    monkeypatch.setattr(media, "run_tool", tool)
    monkeypatch.setattr(media, "verify_link", verify)
    result = asyncio.run(media.Lookup(None, None).youtube("Artist", "Song"))
    assert result["video"] is None


def test_free_sources_fill_media_without_musicbrainz(monkeypatch):
    async def youtube(*args):
        return {"status": "matched", "video": VIDEO}

    async def cover(*args):
        return {"status": "matched", "cover": {"url": IMAGE, "source": "ddgs_spotify"}}

    lookup = media.Lookup(None, SimpleNamespace())
    monkeypatch.setattr(lookup, "youtube", youtube)
    monkeypatch.setattr(lookup, "cover", cover)
    result = asyncio.run(lookup.find("Artist", "Song", {}, want_cover=True, want_video=True))
    assert result["video"] == VIDEO and result["cover"]["url"] == IMAGE
    assert "musicbrainz" not in result["sources"]


def test_failed_source_keeps_other_media_and_uses_fallback_with_backoff(monkeypatch):
    async def youtube(*args):
        raise media.SearchUnavailable

    async def cover(*args):
        return {"status": "matched", "cover": {"url": IMAGE}}

    fallback_calls = []

    async def fallback(*args, **kwargs):
        fallback_calls.append(kwargs)
        return {"status": "not_found"}

    lookup = media.Lookup(None, SimpleNamespace(find=fallback))
    monkeypatch.setattr(lookup, "youtube", youtube)
    monkeypatch.setattr(lookup, "cover", cover)
    result = asyncio.run(lookup.find("Artist", "Song", {}, want_cover=True, want_video=True))
    assert result["status"] == "error" and result["cover"]["url"] == IMAGE
    assert fallback_calls == [{"want_cover": False, "want_video": True}]
    assert lookup.pauses["youtube"] > media.monotonic()


class Process:
    """A fake helper: answers from a list, then never again."""

    def __init__(self, *answers):
        self.answers = [json.dumps(a).encode() + b"\n" for a in answers]
        self.requests = []
        self.returncode = None
        self.stdin = SimpleNamespace(write=self.requests.append, drain=self.drain)
        self.stdout = SimpleNamespace(readline=self.readline)
        self.waiting = asyncio.Event()

    async def drain(self):
        pass

    async def readline(self):
        if self.answers:
            return self.answers.pop(0)
        self.waiting.set()
        await asyncio.Event().wait()

    def kill(self):
        self.returncode = -9

    async def wait(self):
        return self.returncode


def helper(monkeypatch, *processes):
    pending, environments = list(processes), []

    async def create(*args, **kwargs):
        assert args[1:] == ("-m", "app.media_search_tools")
        environments.append(kwargs["env"])
        return pending.pop(0)

    monkeypatch.setattr(media.asyncio, "create_subprocess_exec", create)
    return media.SearchTool(), environments


def test_one_process_serves_every_search_without_receiving_secrets(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "secret-test-value")
    monkeypatch.setenv("YOUTUBE_API_KEY", "secret-test-value")

    async def run():
        process = Process(
            {"status": "ready"},
            {"status": "ok", "items": [1, 2, 3, 4]},
            {"status": "error", "items": []},
            {"status": "ok", "items": []},
        )
        tool, environments = helper(monkeypatch, process)
        with pytest.raises(media.SearchUnavailable):
            await tool.search("youtube", "Not started")
        await tool.start()
        assert await tool.search("youtube", "Artist Song") == [1, 2, 3]
        with pytest.raises(media.SearchUnavailable):
            await tool.search("web", "Provider error")
        await tool.start()
        assert await tool.search("web", "Artist Song") == []
        assert process.returncode is None and len(environments) == 1
        assert json.loads(process.requests[0]) == {"kind": "youtube", "query": "Artist Song"}
        assert not {"ADMIN_TOKEN", "YOUTUBE_API_KEY"} & set(environments[0])

    asyncio.run(run())


def test_cancelled_search_kills_the_process(monkeypatch):
    async def run():
        process = Process({"status": "ready"})
        tool, _ = helper(monkeypatch, process)
        await tool.start()
        task = asyncio.create_task(tool.search("youtube", "Artist Song"))
        await process.waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert process.returncode == -9

    asyncio.run(run())


def test_timed_out_process_is_reaped_then_replaced(monkeypatch):
    async def run():
        stuck = Process({"status": "ready"})
        fresh = Process({"status": "ready"}, {"status": "ok", "items": ["fresh"]})
        tool, environments = helper(monkeypatch, stuck, fresh)
        tool.SEARCH_SECONDS = 0.01
        await tool.start()
        with pytest.raises(media.SearchUnavailable):
            await tool.search("web", "Artist Song")
        assert stuck.returncode == -9
        await tool.start()
        assert await tool.search("web", "Artist Song") == ["fresh"]
        assert len(environments) == 2

    asyncio.run(run())


def test_a_process_that_never_becomes_ready_is_killed(monkeypatch):
    async def run():
        process = Process()
        tool, _ = helper(monkeypatch, process)
        tool.START_SECONDS = 0.01
        with pytest.raises(media.SearchUnavailable):
            await tool.start()
        assert process.returncode == -9 and tool.process is None

    asyncio.run(run())


def test_the_real_helper_starts_once_and_survives_invalid_requests():
    async def run():
        tool = media.SearchTool()
        try:
            await tool.start()
            process = tool.process
            for query in ("", "x" * 2000):
                with pytest.raises(media.SearchUnavailable):
                    await tool.search("youtube", query)
            await tool.start()
            assert tool.process is process and process.returncode is None
        finally:
            await tool.stop()

    asyncio.run(run())


def test_child_adapters_never_download_media_or_use_automatic_backends(monkeypatch):
    import sys

    from app import media_search_tools as tools

    calls, built = [], []

    class Youtube:
        def __init__(self, options):
            built.append(1)
            assert options["extract_flat"] and options["skip_download"]
            assert options["cachedir"] is False and options["playlistend"] == 3

        def extract_info(self, query, download):
            calls.append(query)
            assert download is False
            return {"entries": [{"id": "aaaaaaaaaaa", "title": "Song", "channel": "Artist"}]}

    class Search:
        def __init__(self, timeout):
            assert timeout == 8

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def text(self, query, **options):
            assert options == {"backend": "yahoo,duckduckgo", "max_results": 3}
            return [{"href": TRACK, "title": "snippet is ignored"}]

    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=Youtube))
    import ddgs

    monkeypatch.setattr(ddgs, "DDGS", Search)
    tools.youtube_tool.cache_clear()
    try:
        assert tools.youtube_rows("Artist Song")[0]["id"] == "aaaaaaaaaaa"
        assert tools.youtube_rows("Other Song")[0]["id"] == "aaaaaaaaaaa"
    finally:
        tools.youtube_tool.cache_clear()
    assert calls == ["ytsearch3:Artist Song", "ytsearch3:Other Song"]
    assert built == [1]
    assert tools.web_rows("Artist Song") == [{"url": TRACK}]


def test_spotify_accented_labels_are_decoded_as_utf8():
    def respond(request):
        if request.url.path == "/oembed":
            return httpx.Response(200, json={"title": "Été avec toi", "thumbnail_url": THUMB})
        return httpx.Response(
            200,
            content=page(artist="Adèle Castillon", title="Été avec toi").encode("utf-8"),
            headers={"content-type": "text/html; charset=utf-8"},
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await media.spotify_cover(client, "Adèle Castillon", "Été avec toi", {}, TRACK)

    assert asyncio.run(run())["url"] == IMAGE


def test_spotify_streamed_metadata_after_head_is_still_checked():
    class Streaming(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"<head><title>Spotify</title></head><body>"
            yield page().encode()

    def respond(request):
        if request.url.path == "/oembed":
            return httpx.Response(200, json={"title": "Song", "thumbnail_url": THUMB})
        return httpx.Response(200, stream=Streaming(), headers={"content-type": "text/html"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await media.spotify_cover(client, "Artist", "Song", {}, TRACK)

    assert asyncio.run(run())["url"] == IMAGE


def test_spotify_album_art_identifier_is_independent_of_resolution():
    original = "https://i.scdn.co/image/ab67616d0000b27343db3f10cf8ceb525ef193ac"
    thumbnail = "https://image-cdn-fa.spotifycdn.com/image/ab67616d00001e0243db3f10cf8ceb525ef193ac"
    assert media.artwork_id(original) == media.artwork_id(thumbnail)
    assert media.artwork_id(original) != media.artwork_id(thumbnail[:-1] + "b")


def test_disabled_ddgs_backends_do_not_trigger_an_automatic_fallback(monkeypatch):
    import ddgs.engines

    from app import media_search_tools as tools

    monkeypatch.setattr(ddgs.engines, "ENGINES", {"text": {}})
    with pytest.raises(ValueError, match="No configured"):
        tools.web_rows("Artist Song")
