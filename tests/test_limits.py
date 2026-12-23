import asyncio

import httpx
import pytest

from app.config import settings
from app.models import Station
from app.services.metadata import fetch_metadata


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks, delay=0):
        self.chunks = chunks
        self.delay = delay

    async def __aiter__(self):
        for chunk in self.chunks:
            await asyncio.sleep(self.delay)
            yield chunk


def run_fetch(response, station=None, timeout=1):
    station = station or Station(stream_url="https://radio.example/live", source_type="icy")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as c:
            return await fetch_metadata(station, timeout, c)

    return asyncio.run(run())


def test_reject_huge_icy_interval_before_reading():
    with pytest.raises(ValueError, match="ICY"):
        run_fetch(httpx.Response(200, headers={"icy-metaint": "999999999"}, stream=Chunks([])))


def test_icy_metadata_and_no_audio_saved():
    raw = b"StreamTitle='Artist - Track';"
    padded = raw.ljust(32, b"\0")
    metadata = run_fetch(
        httpx.Response(
            200, headers={"icy-metaint": "4"}, stream=Chunks([b"aaaa" + b"\x02" + padded])
        )
    )
    assert (metadata.artist, metadata.title) == ("Artist", "Track")


@pytest.mark.parametrize(
    ("name", "text", "music"),
    [
        ("RFM", "RFM - Le Meilleur De La Musique", False),
        ("Europe 2", "Europe 2 - Pop Radio", False),
        ("RFM", "ELSA - T'En Vas Pas", True),
    ],
)
def test_icy_station_slogan_is_not_music(name, text, music):
    raw = f"StreamTitle='{text}';StreamUrl='';".encode().ljust(80, b"\0")
    station = Station(name=name, stream_url="https://radio.example/live", source_type="icy")
    response = httpx.Response(
        200, headers={"icy-metaint": "4"}, stream=Chunks([b"aaaa" + b"\x05" + raw])
    )
    assert run_fetch(response, station).is_music is music


def icy_block(text):
    raw = text.encode()
    size = -(-len(raw) // 16)
    return b"aaaa" + bytes([size]) + raw.ljust(size * 16, b"\0")


AD = icy_block("StreamTitle='';StreamUrl='';adw_ad='true';insertionType='preroll';")
SONG = icy_block("StreamTitle='ELSA - T'En Vas Pas';StreamUrl='';")


def icy_response(chunks, delay=0):
    return httpx.Response(200, headers={"icy-metaint": "4"}, stream=Chunks(chunks, delay))


def test_icy_title_is_read_after_startup_ad_beyond_usual_deadline():
    quiet = b"aaaa\0"
    chunks = [AD + quiet * 900, quiet * 900, quiet * 900, quiet * 900 + SONG]
    metadata = run_fetch(icy_response(chunks, 0.04), timeout=0.1)
    assert (metadata.artist, metadata.title) == ("ELSA", "T'En Vas Pas")


def test_icy_block_split_across_chunks():
    stream = AD + SONG
    metadata = run_fetch(icy_response([stream[i : i + 3] for i in range(0, len(stream), 3)]))
    assert metadata.title == "T'En Vas Pas"


def test_icy_startup_ad_reading_is_bounded(monkeypatch):
    monkeypatch.setattr("app.services.metadata.STARTUP_AD_SECONDS", 0.05)
    with pytest.raises(TimeoutError):
        run_fetch(icy_response([AD] + [b"aaaa\0"] * 100, 0.01))
    monkeypatch.setattr("app.services.metadata.STARTUP_AD_BYTES", 4096)
    monkeypatch.setattr(settings, "max_response_bytes", 4096)
    with pytest.raises(ValueError, match="ICY"):
        run_fetch(icy_response([AD] + [b"aaaa\0" * 400] * 4))


def test_icy_without_title_or_ad_stops_at_first_block():
    assert run_fetch(icy_response([icy_block("StreamTitle='';"), SONG])) is None


@pytest.mark.parametrize("source_type", ["json", "html"])
def test_web_body_without_content_length_is_bounded(monkeypatch, source_type):
    monkeypatch.setattr(settings, "max_response_bytes", 4096)
    station = Station(
        source_type=source_type,
        metadata_url="https://radio.example/current",
        json_title_path="title",
        html={"title_selector": ".title"},
    )
    with pytest.raises(ValueError, match="volumineuse"):
        run_fetch(httpx.Response(200, stream=Chunks([b"x" * 8192])), station)


def test_reject_compressed_response():
    with pytest.raises(ValueError, match="Compression"):
        run_fetch(httpx.Response(200, headers={"content-encoding": "gzip"}, stream=Chunks([])))


def test_total_deadline_even_when_data_keeps_arriving():
    with pytest.raises(TimeoutError):
        run_fetch(
            httpx.Response(
                200, headers={"icy-metaint": "65536"}, stream=Chunks([b"x"] * 100, delay=0.01)
            ),
            timeout=0.03,
        )
