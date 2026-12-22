"""Generate a reproducible synthetic SQLite database for performance measurements.

The schema comes from the real migrations and the real station configuration; plays,
catalogue entries and popularity follow a fixed seed. No production data is used.
"""

import argparse
import json
import os
import random
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.services.packed_json import pack  # noqa: E402

INSERT_PLAY = (
    "INSERT INTO plays(track_id, station_id, artist, title, raw_metadata, detected_at, "
    "last_seen_at, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)
INSERT_METADATA = (
    "INSERT INTO track_metadata(id, artist, title, status, provider, selected, candidates, "
    "lyrics, lyrics_candidates, manual, checked_at, lyrics_status, automatic_done, attempts, "
    "revision, primary_genre) VALUES (?, ?, ?, 'matched', 'deezer', ?, ?, NULL, ?, 0, ?, "
    "'not_found', 1, ?, 0, ?)"
)
GENRES = ["Pop", "Rap/Hip Hop", "Dance", "R&B", "Rock", "Electro", "Variété française"]


def schema(path: Path) -> None:
    environment = {**os.environ, "DATABASE_URL": f"sqlite:///{path}"}
    for command in (["alembic", "upgrade", "head"], [sys.executable, "scripts/seed.py"]):
        subprocess.run(command, cwd=ROOT, env=environment, check=True, capture_output=True)


def selected(track_id, artist, title, number, rng):
    provider_id = str(100000 + number)
    return {
        "provider": "deezer",
        "provider_id": provider_id,
        "id": f"deezer:{provider_id}",
        "artist": artist,
        "title": title,
        "album": f"Album {number // 12}",
        "duration": rng.randint(140, 280),
        "cover_url": f"https://cdn-images.dzcdn.net/images/cover/{track_id[:32]}/500x500.jpg",
        "preview_url": f"https://cdnt-preview.dzcdn.net/api/1/1/{track_id[:8]}.mp3",
        "genres": [GENRES[number % len(GENRES)]],
        "release_date": "2024-01-01",
    }


def proposals(choice, words, rng):
    """Candidates, lyrics proposals and attempts of the sizes measured in production.

    About 26 KiB per entry before compression: with light entries, measurements missed
    that reading the catalogue was the heaviest work of the server."""

    def text(length):
        return " ".join(rng.choices(words, k=length // 5))[:length]

    candidates = [
        {
            **choice,
            "provider_id": str(rng.randrange(10**9)),
            "title": text(20),
            "album": text(20),
            "cover_url": f"https://cdn-images.dzcdn.net/images/cover/{rng.getrandbits(128):032x}.jpg",
            "preview_url": f"https://cdnt-preview.dzcdn.net/api/1/1/{rng.getrandbits(256):064x}.mp3",
        }
        for _ in range(14)
    ]
    lyrics = [
        {"id": str(n), "title": text(20), "plain": text(1500), "synced": text(1900)}
        for n in range(rng.randint(0, 6))
    ]
    attempts = {"deezer": {"status": "matched", "candidates": candidates}}
    return pack(candidates), pack(lyrics), pack(attempts)


def generate(path: Path, days: int, tracks: int, seed: int, plays_per_hour: float) -> dict:
    sys.path.insert(0, str(ROOT))
    from app.services.track_identity import identity

    if path.exists():
        raise FileExistsError(path)
    started = time.monotonic()
    schema(path)
    rng = random.Random(seed)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=OFF")
    stations = [row[0] for row in connection.execute("SELECT id FROM stations ORDER BY id")]
    artists = [f"Artiste Synthétique {n}" for n in range(max(10, tracks // 5))]
    catalogue = [(rng.choice(artists), f"Titre {n} (version {n % 3})") for n in range(tracks)]
    keys = [identity(artist, title) for artist, title in catalogue]
    weights = [1 / (rank + 1) ** 0.9 for rank in range(tracks)]
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    checked = now.isoformat(" ")
    metadata = []
    letters = "abcdefghijklmnopqrstuvwxyzéàè"
    words = ["".join(rng.choices(letters, k=rng.randint(2, 9))) for _ in range(6000)]
    for number, ((artist, title), key) in enumerate(zip(catalogue, keys, strict=True)):
        if rng.random() < 0.85:
            choice = selected(key, artist, title, number, rng)
            candidates, lyrics, attempts = proposals(choice, words, rng)
            metadata.append(
                (
                    key,
                    artist,
                    title,
                    json.dumps(choice),
                    candidates,
                    lyrics,
                    checked,
                    attempts,
                    choice["genres"][0],
                )
            )
    connection.executemany(INSERT_METADATA, metadata)
    connection.commit()
    gap = 3600 / plays_per_hour
    batch, total = [], 0
    for station in stations:
        moment = now - timedelta(days=days, seconds=rng.uniform(0, gap))
        while moment < now:
            index = rng.choices(range(tracks), weights)[0]
            artist, title = catalogue[index]
            raw = json.dumps({"artist": artist, "title": title, "provider": "synthetic"})
            detected = moment.isoformat(" ")
            seen = (moment + timedelta(seconds=180)).isoformat(" ")
            batch.append((keys[index], station, artist, title, raw, detected, seen, "json"))
            moment += timedelta(seconds=rng.uniform(gap * 0.6, gap * 1.4))
            if len(batch) >= 20000:
                connection.executemany(INSERT_PLAY, batch)
                connection.commit()
                total += len(batch)
                batch = []
    connection.executemany(INSERT_PLAY, batch)
    connection.commit()
    total += len(batch)
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.close()
    return {
        "path": str(path),
        "stations": len(stations),
        "plays": total,
        "catalogue": len(metadata),
        "seconds": round(time.monotonic() - started, 1),
        "bytes": path.stat().st_size,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--days", type=int, default=120)
    parser.add_argument("--tracks", type=int, default=15000)
    parser.add_argument("--plays-per-hour", type=float, default=15)
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    summary = generate(args.output, args.days, args.tracks, args.seed, args.plays_per_hour)
    print(json.dumps(summary, ensure_ascii=False))
