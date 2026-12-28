"""Hide past programme names and set aside events recorded twice. Dry run by default.

Nothing is lost: hidden titles stay in the history (blacklist, reversible) and removed
duplicates are first written to data/archives/duplicates-<date>.jsonl."""

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, func, select

from app.config import settings
from app.database import SessionLocal
from app.models import GlobalExclusion, MusicReview, Play, Station
from app.services.exclusions import exclusion_id
from app.services.music import REVIEW, SHOW, classify, hide, plain

SAME_EVENT = timedelta(hours=6)


def programmes(db, apply):
    names = dict(db.execute(select(Station.id, Station.name)).all())
    blocked = {
        (plain(a), plain(t))
        for a, t in db.execute(select(GlobalExclusion.artist, GlobalExclusion.title))
    }
    counts = {SHOW: [0, 0], REVIEW: [0, 0]}
    rows = db.execute(
        select(
            Play.artist,
            Play.title,
            func.min(Play.station_id),
            func.max(Play.station_id),
            func.count(),
            func.min(Play.detected_at),
            func.max(Play.detected_at),
        ).group_by(Play.artist, Play.title)
    ).all()
    for artist, title, station_id, last_station, plays, first, last in rows:
        kind, reason = classify(names.get(station_id, ""), artist, title)
        if (plain(artist), plain(title)) in blocked:
            kind, reason = SHOW, "blacklist"
        elif kind == SHOW and station_id != last_station:
            # Heard elsewhere under the same label: possible song, unless it is the same brand.
            if classify(names.get(last_station, ""), artist, title)[0] != SHOW:
                kind, reason = REVIEW, "station_name"
        if kind not in counts:
            continue
        key = exclusion_id(artist, title)
        review = db.get(MusicReview, key)
        if review is not None and review.manual:
            continue
        counts[kind][0] += 1
        counts[kind][1] += plays
        print(f"{kind:7}{plays:6}  {artist} | {title}  [{reason}]")
        if not apply:
            continue
        if kind == SHOW:
            hide(db, artist, title)
        if review is None:
            db.add(
                MusicReview(
                    id=key,
                    artist=artist,
                    title=title,
                    station_id=station_id,
                    kind=kind,
                    reason=reason,
                    first_seen_at=first,
                    last_seen_at=last,
                )
            )
            db.flush()
    print("Programmes (titres, passages) :", counts)


def source_event(raw):
    try:
        value = json.loads(raw)
        return value.get("event_id") or value.get("start")
    except (ValueError, AttributeError):
        return None


def duplicates(db, apply):
    """Same station and same event identity given by the source: never a rebroadcast."""
    seen, extra = {}, []
    query = select(Play.id, Play.station_id, Play.track_id, Play.raw_metadata, Play.detected_at)
    for play_id, station, track, raw, at in db.execute(
        query.order_by(Play.detected_at, Play.id).execution_options(yield_per=5000)
    ):
        event = source_event(raw)
        if event is None:
            continue
        key = (station, track, event)
        if key in seen and at - seen[key] <= SAME_EVENT:
            extra.append(play_id)
        else:
            seen[key] = at
    print("Même événement enregistré plusieurs fois :", len(extra))
    if not apply or not extra:
        return
    folder = Path(settings.archive_directory)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"duplicates-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.jsonl"
    with target.open("x", encoding="utf-8") as output:
        for start in range(0, len(extra), 500):
            for play in db.scalars(select(Play).where(Play.id.in_(extra[start : start + 500]))):
                row = {c.key: getattr(play, c.key) for c in Play.__table__.columns}
                output.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    for start in range(0, len(extra), 500):
        db.execute(delete(Play).where(Play.id.in_(extra[start : start + 500])))
    print("Copie conservée :", target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    options = parser.parse_args()
    with SessionLocal() as db:
        programmes(db, options.apply)
        duplicates(db, options.apply)
        if options.apply:
            db.commit()


if __name__ == "__main__":
    main()
