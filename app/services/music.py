"""Music or not: programme names, jingles and slogans sent by radios as if they were songs.

The rules only answer "no" on solid grounds. Anything doubtful is counted as music and
listed for the administrator, whose decision always wins."""

import re
from datetime import UTC, datetime

from sqlalchemy import select

from app.models import GlobalExclusion, MusicReview
from app.services.exclusions import exclusion_id, normalized_pair
from app.services.search_text import normalize_search

MUSIC, SHOW, REVIEW = "music", "show", "review"

SLOT = re.compile(r"\b\d{1,2} ?h(?: ?\d{2})?\b")
SLOGAN = re.compile(
    r"\bhit music only\b|\bnon stop\b|\bplaylist\b|\ben direct\b"
    r"|\b(?:votre|vos)\b|\bretrouvez\b|\b(?:les|top) \d+ hits\b|\bles djs stars\b"
    r"|\b(?:chaque|tous les|toutes les) (?:soirs?|matins?|jours?|semaines?|week ?ends?)\b"
)


def plain(value):
    """Letters and digits only: « MANU SUR NRJ ! » and « Manu sur NRJ » are the same line."""
    return " ".join(re.sub(r"[\W_]+", " ", normalize_search(value or "")).split())


def brand(station_name):
    name = plain(station_name)
    return "skyrock" if "skyrock" in name.split() else name


def _contains(text, words):
    return f" {words} " in f" {text} "


def classify(station_name, artist, title):
    """Return (kind, reason) from the text alone."""
    name, a, t = brand(station_name), plain(artist), plain(title)
    if not name:
        return MUSIC, None
    # « NRJ - Hit Music Only », « SKYROCK - Planète Rap », « NRJ en direct - … »
    if a == name or a.startswith(f"{name} "):
        return SHOW, "station_as_artist"
    slot, slogan = bool(SLOT.search(a)), bool(SLOGAN.search(a))
    if t == name:
        # A song may really be called like the station: only a slogan settles it.
        return (SHOW, "station_as_title") if not a or slot or slogan else (REVIEW, "station_name")
    if _contains(t, name):
        if not a or slot or slogan or _contains(a, name):
            return SHOW, "station_programme"
        if re.search(rf"\bmixe(?:nt)? sur {re.escape(name)}\b", t):
            return SHOW, "station_mix"
        return REVIEW, "station_name"
    if _contains(a, name) or slot:
        return REVIEW, "slogan"
    return MUSIC, None


def blacklisted(db, artist, title):
    """The blacklist, whatever the punctuation of this observation."""
    if db.get(GlobalExclusion, exclusion_id(artist, title)) is not None:
        return True
    wanted = plain(artist), plain(title)
    if not wanted[1]:
        return False
    return any(
        (plain(a), plain(t)) == wanted
        for a, t in db.execute(select(GlobalExclusion.artist, GlobalExclusion.title))
    )


def judge(db, station, artist, title):
    """The administrator's decision when there is one, the rules otherwise.

    What the rules reject or doubt is remembered (not committed) for the review page."""
    key = exclusion_id(artist, title)
    review = db.get(MusicReview, key)
    if review is not None and review.manual:
        return review.kind, review.reason
    kind, reason = classify(station.name, artist, title)
    if kind != MUSIC:
        now = datetime.now(UTC)
        if review is None:
            db.add(
                MusicReview(
                    id=key,
                    artist=artist,
                    title=title,
                    station_id=station.id,
                    kind=kind,
                    reason=reason,
                    first_seen_at=now,
                    last_seen_at=now,
                )
            )
        else:
            review.kind, review.reason, review.last_seen_at = kind, reason, now
    return kind, reason


def hide(db, artist, title):
    key = exclusion_id(artist, title)
    if db.get(GlobalExclusion, key) is None:
        a, t = normalized_pair(artist, title)
        db.add(
            GlobalExclusion(
                id=key, artist=artist, title=title, artist_normalized=a, title_normalized=t
            )
        )
        return True
    return False


def accept(db, artist, title):
    """The administrator says this is music, even if the rules disagree."""
    key, now = exclusion_id(artist, title), datetime.now(UTC)
    review = db.get(MusicReview, key)
    if review is None:
        review = MusicReview(
            id=key, artist=artist, title=title, first_seen_at=now, last_seen_at=now
        )
        db.add(review)
    review.kind, review.manual, review.decided_at = MUSIC, True, now
    return review


def decide(db, review, music):
    """A reversible decision: the history is kept, only hidden or shown again."""
    if music:
        accept(db, review.artist, review.title)
        entry = db.get(GlobalExclusion, review.id)
        if entry is not None:
            db.delete(entry)
    else:
        review.kind, review.manual, review.decided_at = SHOW, True, datetime.now(UTC)
        hide(db, review.artist, review.title)
    db.commit()
