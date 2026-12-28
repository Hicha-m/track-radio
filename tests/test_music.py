import json
import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.database import make_engine
from app.models import Base, GlobalExclusion, MusicReview, Play, Station
from app.services.collector import record_metadata
from app.services.exclusions import exclusion_id
from app.services.metadata import TrackMetadata as Observation
from app.services.music import MUSIC, REVIEW, SHOW, classify, hide

AUTH = {"Authorization": "Bearer test-admin-token"}


def radio(db, name="NRJ"):
    station = Station(name=name, slug=name.lower(), stream_url="https://example.test/live")
    db.add(station)
    db.commit()
    return station


def observe(db, station, artist, title, start=None, event=None):
    raw = json.dumps({"start": start, "event_id": event})
    return record_metadata(db, station, Observation(artist, title, raw, "json", start, event))


@pytest.mark.parametrize(
    ("station", "artist", "title"),
    [
        ("NRJ", "De 6h à 10h", "Manu sur NRJ"),
        ("NRJ", "DE 6H A 10H", "MANU SUR NRJ !"),
        ("NRJ", "Hit Music Only !", "NRJ"),
        ("NRJ", "Hit Music Only !", "DOUBLE F SUR NRJ"),
        (
            "NRJ",
            "Chaque soir, de 20h à minuit, retrouvez votre bande de potes",
            "Le SuperShow sur NRJ",
        ),
        ("NRJ", "La BO de votre retour à la maison", "Le 16/18 sur NRJ"),
        ("NRJ", "Les 30 Hits à mettre dans votre Playlist !", "HIT LIST NRJ avec Marine"),
        ("NRJ", "Les DJs Stars mixent sur NRJ !", "NRJ EXTRAVADANCE"),
        ("NRJ", "Tous les matins à 7h05 !", "NRJ DOUBLE VOTRE SALAIRE"),
        ("NRJ", "11H20 PLAYLIST MIXEE", "MAINTENANT VOS HITS PREFERES MIXES SUR NRJ"),
        ("NRJ", "NRJ", "NRJ en direct : Hit Music Only"),
        ("Mouv'", None, "Mouv’"),
        ("Fun Radio", None, "MIX FUN RADIO 0312 BLOC 2"),
        ("Fun Radio", "Party Fun", "Lucas & Steve mixent sur Fun Radio"),
        ("Skyrock Lille", "SKYROCK", "Planète Rap"),
        ("Skyrock Klassiks", "Skyrock KLASSIKS", "Futur Klassik"),
        ("Hit Skyrock", "SKYROCK", "Hit Skyrock"),
    ],
)
def test_programmes_and_jingles_are_not_music(station, artist, title):
    assert classify(station, artist, title)[0] == SHOW


@pytest.mark.parametrize(
    ("station", "artist", "title", "kind"),
    [
        ("Skyrock Abidjan", "Himra, Mauvais Djo", "C'EST PAS UN JEU", MUSIC),
        ("RFM", "CHRISTOPHE WILLEM", "Double Jeu", MUSIC),
        ("RFM", "QUEEN", "The Show Must Go On", MUSIC),
        ("Mouv'", None, "THE COLLEAGUES & VEDO", MUSIC),
        ("Mouv'", None, "Bisso Na Bisso", MUSIC),
        ("NRJ", "Magic System", "Chérie Coco", MUSIC),
        ("Skyrock Rap", "Gims, The Shin Sekai", "Ca Marche sur Skyrock - Inédit", REVIEW),
        ("Europe 2", "LOUANE", "Secret (Live Europe 2)", REVIEW),
        ("Mouv'", "HUGO CHAD", "mouv", REVIEW),
        ("NRJ", "Maroon 5", "Animals", MUSIC),
        ("", None, "Anything", MUSIC),
    ],
)
def test_real_songs_are_never_rejected(station, artist, title, kind):
    assert classify(station, artist, title)[0] == kind


def test_programmes_between_songs_are_never_recorded(db):
    station = radio(db)
    assert observe(db, station, "Artist", "Song")[1]
    for _ in range(3):
        assert observe(db, station, "De 6h à 10h", "Manu sur NRJ") == (None, False)
        assert observe(db, station, "Hit Music Only !", "NRJ") == (None, False)
    assert observe(db, station, "Artist", "Next song")[1]
    assert [p.title for p in db.query(Play).order_by(Play.id)] == ["Song", "Next song"]
    assert {r.kind for r in db.scalars(select(MusicReview))} == {SHOW}


def icy(db, station, artist, title):
    return record_metadata(db, station, Observation(artist, title, title, "icy"))


@pytest.mark.regression
def test_song_resumed_after_a_jingle_is_the_same_broadcast(db):
    """RFM, December 2026: « This Love » recorded twice in three minutes."""
    station = radio(db, "RFM")
    first, _ = icy(db, station, "MAROON 5", "This Love")
    for _ in range(2):
        assert icy(db, station, "RFM", "Le meilleur de la musique") == (None, False)
    again, created = icy(db, station, "MAROON 5", "This Love")
    assert (again.id, created) == (first.id, False)
    assert icy(db, station, "MAROON 5", "This Love") == (first, False)
    icy(db, station, "RFM", "Le meilleur de la musique")
    first.last_seen_at = datetime.now(UTC) - timedelta(minutes=20)
    db.commit()
    assert icy(db, station, "MAROON 5", "This Love")[1]


@pytest.mark.regression
def test_late_server_does_not_bring_the_previous_song_back(db):
    """Europe 2, December 2026: 7 Years, Self Aware, 7 Years, Self Aware in 40 seconds."""
    station = radio(db, "Europe 2")
    old, _ = icy(db, station, "LUKAS GRAHAM", "7 Years")
    new, _ = icy(db, station, "TEMPER CITY", "Self Aware")
    assert icy(db, station, "LUKAS GRAHAM", "7 Years") == (new, False)
    assert icy(db, station, "TEMPER CITY", "Self Aware") == (new, False)
    new.detected_at = datetime.now(UTC) - timedelta(minutes=3)
    old.detected_at = new.detected_at - timedelta(minutes=3)
    db.commit()
    assert icy(db, station, "LUKAS GRAHAM", "7 Years")[1]


def test_blacklist_ignores_punctuation_and_case(db):
    station = radio(db, "Radio")
    hide(db, "SOME DJ", "Jingle, du soir !")
    db.commit()
    assert observe(db, station, "Some DJ", "JINGLE DU SOIR") == (None, False)
    assert db.query(Play).count() == 0


def test_administrator_decision_wins_and_is_reversible(client, db):
    station = radio(db)
    observe(db, station, "De 6h à 10h", "Manu sur NRJ")
    item = client.get("/api/admin/music?state=show", headers=AUTH).json()["items"][0]
    assert (item["title"], item["station"]) == ("Manu sur NRJ", "NRJ")
    url = f"/api/admin/music/{item['id']}"
    assert client.post(url, json={"music": True}, headers=AUTH).json()["kind"] == MUSIC
    assert observe(db, station, "De 6h à 10h", "Manu sur NRJ")[1]
    assert client.post(url, json={"music": False}, headers=AUTH).json()["kind"] == SHOW
    assert db.get(GlobalExclusion, item["id"]) is not None
    assert db.query(Play).count() == 1
    decided = client.get("/api/admin/music?state=decided", headers=AUTH).json()
    assert decided["total"] == 1
    assert client.post("/api/admin/music/none", json={"music": True}, headers=AUTH).status_code == (
        404
    )


def test_music_reviews_require_the_administrator(client):
    assert client.get("/api/admin/music").status_code in {401, 403}


def test_restoring_a_blacklisted_programme_resumes_its_collection(client, db):
    station = radio(db)
    hide(db, "Hit Music Only !", "NRJ")
    db.commit()
    key = exclusion_id("Hit Music Only !", "NRJ")
    assert client.delete(f"/api/admin/exclusions/{key}", headers=AUTH).status_code == 200
    assert observe(db, station, "Hit Music Only !", "NRJ")[1]


@pytest.mark.regression
def test_simultaneous_collections_record_one_broadcast(tmp_path):
    engine = make_engine(f"sqlite:///{(tmp_path / 'race.db').as_posix()}", pool_size=4)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        station = radio(db, "Radio").id
    for event in range(15):
        barrier = threading.Barrier(3)

        def collect(event=event, barrier=barrier):
            with factory() as db:
                known = db.get(Station, station)
                barrier.wait()
                observe(db, known, "Artist", f"Song {event}", 1000 + event, f"e:{event}")

        threads = [threading.Thread(target=collect) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    with factory() as db:
        assert db.query(Play).count() == 15
    engine.dispose()


def test_history_cleaning_hides_programmes_and_keeps_a_copy_of_duplicates(
    db, tmp_path, monkeypatch, capsys
):
    from app.config import settings
    from scripts import clean_history

    monkeypatch.setattr(settings, "archive_directory", str(tmp_path))
    station, other = radio(db), radio(db, "Skyrock")
    now = datetime.now(UTC)

    def play(where, artist, title, minutes, **raw):
        at = now + timedelta(minutes=minutes)
        db.add(
            Play(
                station_id=where.id,
                artist=artist,
                title=title,
                raw_metadata=json.dumps(raw),
                detected_at=at,
                last_seen_at=at,
                source="json",
            )
        )

    play(station, "De 6h à 10h", "Manu sur NRJ", 0)
    play(station, "Artist", "Song", 1, start=5)
    play(station, "Artist", "Song", 2, start=5)
    play(station, "Artist", "Song", 3, start=6)
    play(other, "Artist", "Song", 3, start=5)
    db.commit()

    class Shared(Session):
        def __exit__(self, *_):
            return None

    monkeypatch.setattr(clean_history, "SessionLocal", lambda: Shared(db.get_bind()))
    monkeypatch.setattr("sys.argv", ["clean_history"])
    clean_history.main()
    db.expire_all()
    assert db.query(Play).count() == 5 and db.query(GlobalExclusion).count() == 0
    monkeypatch.setattr("sys.argv", ["clean_history", "--apply"])
    clean_history.main()
    db.expire_all()
    assert db.query(Play).count() == 4
    assert db.get(GlobalExclusion, exclusion_id("De 6h à 10h", "Manu sur NRJ")) is not None
    copies = [json.loads(line) for f in tmp_path.glob("*.jsonl") for line in f.open()]
    assert [c["title"] for c in copies] == ["Song"]
    assert "Copie conservée" in capsys.readouterr().out
