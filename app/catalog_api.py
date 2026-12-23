"""Read stored metadata; authenticated searches and corrections."""

import asyncio
from collections import OrderedDict
from datetime import UTC, datetime
from time import monotonic
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Play, Station, TrackMetadata
from app.security import require_admin
from app.services.catalog import (
    cover_link,
    fetch_json,
    identity,
    public_metadata,
    safe_url,
    search_lyrics,
    search_provider,
)
from app.services.catalog_completion import candidate_completions, complete_from_candidate
from app.services.exclusions import canonical_exclusions, ensure_visible
from app.services.explorer import ExploreFilters, conditions

router = APIRouter(prefix="/api/catalog")
Db = Annotated[Session, Depends(get_db)]


@router.get("/{key}/youtube")
async def youtube_video(
    key: str, request: Request, db: Db, exclusions: str = Query("", max_length=12000)
):
    from app.services.youtube import discover

    # SQLite reads run in a worker thread, never on the event loop.
    artist, title = await asyncio.to_thread(visible_recording, request, db, key, exclusions)
    result = await discover(artist, title, db, key)
    await asyncio.to_thread(video_visible, request, db, artist, title)
    return result


def visible_recording(request, db, key, exclusions):
    import json

    from app.services.exclusions import normalized_pair

    recording = db.get(TrackMetadata, key) or db.scalar(
        select(Play).where(Play.track_id == key).limit(1)
    )
    if recording is None:
        raise HTTPException(404, "Musique introuvable.")
    video_visible(request, db, recording.artist, recording.title)
    try:
        hidden = json.loads(canonical_exclusions(exclusions) or "[]")
    except ValueError:
        raise HTTPException(422, "Exclusions invalides.") from None
    if any(
        normalized_pair(t.get("artist"), t["title"])
        == normalized_pair(recording.artist, recording.title)
        for t in hidden
    ):
        raise HTTPException(404, "Musique introuvable.")
    artist, title = recording.artist, recording.title
    db.commit()
    return artist, title


def video_visible(request, db, artist, title):
    import json

    from app.models import GlobalExclusion
    from app.services.exclusions import exclusion_id, normalized_pair

    try:
        hidden = json.loads(
            canonical_exclusions(request.query_params.get("exclusions", "")) or "[]"
        )
    except ValueError:
        raise HTTPException(422, "Exclusions invalides.") from None
    if db.get(GlobalExclusion, exclusion_id(artist, title)) or any(
        normalized_pair(row.get("artist"), row["title"]) == normalized_pair(artist, title)
        for row in hidden
    ):
        raise HTTPException(404, "Musique introuvable.")


class VideoChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate_id: str | None = Field(None, pattern=r"^[A-Za-z0-9_-]{11}$")
    automatic: bool = False
    revision: int = Field(ge=0)


@router.get("/{key}/youtube/state", dependencies=[Depends(require_admin)])
def video_state(key: str, request: Request, db: Db):
    from app.models import YouTubeMatch
    from app.services.youtube import public

    entry = find(db, key)
    video_visible(request, db, entry.artist, entry.title)
    match = db.get(YouTubeMatch, key)
    return (
        public(match)
        if match
        else {
            "status": "pending",
            "candidates": [],
            "selected": None,
            "manual": False,
            "revision": 0,
            "checked_at": None,
        }
    )


@router.post("/{key}/youtube/search", dependencies=[Depends(require_admin)])
async def video_search(key: str, request: Request, db: Db):
    from app.services.youtube import discover

    def recording():
        entry = find(db, key)
        video_visible(request, db, entry.artist, entry.title)
        db.commit()
        return entry.artist, entry.title

    artist, title = await asyncio.to_thread(recording)
    result = await discover(artist, title, db, key, refresh=True)
    await asyncio.to_thread(video_visible, request, db, artist, title)
    return result


@router.post("/{key}/youtube/choice", dependencies=[Depends(require_admin)])
def video_choice(key: str, payload: VideoChoice, request: Request, db: Db):
    from app.models import YouTubeMatch
    from app.services.youtube import public

    entry = find(db, key)
    video_visible(request, db, entry.artist, entry.title)
    match = db.get(YouTubeMatch, key)
    if match is None or match.revision != payload.revision:
        raise HTTPException(409, "Les propositions ont changé. Rouvrez la fiche.")
    selected = next((c for c in match.candidates if c["id"] == payload.candidate_id), None)
    if payload.candidate_id and selected is None:
        raise HTTPException(422, "Vidéo absente des propositions vérifiées.")
    if payload.automatic:
        # Explicitly release a manual choice; the next requested search may replace it.
        from app.services.youtube import automatic_choice

        selected = automatic_choice(entry.artist, entry.title, match.candidates)
    changed = db.execute(
        update(YouTubeMatch)
        .where(
            YouTubeMatch.track_id == key,
            YouTubeMatch.revision == payload.revision,
        )
        .values(
            selected=selected,
            manual=not payload.automatic,
            status="matched"
            if selected
            else "ambiguous"
            if payload.automatic and match.candidates
            else "rejected",
            revision=payload.revision + 1,
            lease_until=None,
        )
    )
    if changed.rowcount != 1:
        db.rollback()
        raise HTTPException(409, "Les propositions ont changé. Rouvrez la fiche.")
    db.commit()
    db.expire_all()
    return public(db.get(YouTubeMatch, key))


class YouTubeLink(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    url: str = Field(min_length=1, max_length=2048)
    revision: int = Field(ge=0)


@router.post("/{key}/youtube/link", dependencies=[Depends(require_admin)])
async def video_link(key: str, payload: YouTubeLink, request: Request, db: Db):
    from app.models import YouTubeMatch
    from app.services.youtube import public, queue, verify_link, video_id_from_url

    try:
        video_id_from_url(payload.url)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None

    def expected():
        entry = find(db, key)
        video_visible(request, db, entry.artist, entry.title)
        artist, title, revision = entry.artist, entry.title, entry.revision
        previous = db.get(YouTubeMatch, key)
        if (previous.revision if previous else 0) != payload.revision:
            raise HTTPException(409, "Les propositions ont changé. Rouvrez la fiche.")
        db.commit()
        return artist, title, revision

    artist, title, revision = await asyncio.to_thread(expected)
    candidate = await verify_link(artist, title, payload.url)

    def store():
        db.expire_all()
        entry = find(db, key)
        video_visible(request, db, entry.artist, entry.title)
        if entry.revision != revision:
            raise HTTPException(409, "Les propositions ont changé. Rouvrez la fiche.")
        queue(db, key, artist, title)
        previous = db.get(YouTubeMatch, key, populate_existing=True)
        candidates = [
            candidate,
            *[c for c in (previous.candidates or []) if c.get("id") != candidate["id"]],
        ][:10]
        changed = db.execute(
            update(YouTubeMatch)
            .where(
                YouTubeMatch.track_id == key,
                YouTubeMatch.revision == payload.revision,
            )
            .values(
                selected=candidate,
                candidates=candidates,
                status="matched",
                manual=True,
                checked_at=datetime.now(UTC),
                retry_at=None,
                lease_until=None,
                revision=payload.revision + 1,
            )
        )
        if changed.rowcount != 1:
            db.rollback()
            raise HTTPException(409, "Les propositions ont changé. Rouvrez la fiche.")
        db.commit()
        db.expire_all()
        return public(db.get(YouTubeMatch, key))

    return await asyncio.to_thread(store)


class Search(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    provider: Literal[
        "deezer", "itunes", "spotify", "lrclib", "musicbrainz", "lastfm", "lyricsovh"
    ] = "deezer"
    artist: str = Field("", max_length=300)
    title: str = Field(min_length=1, max_length=500)
    page: int = Field(1, ge=1, le=1000)
    limit: int = Field(15, ge=1, le=25)


class Correction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: Literal["recording", "lyrics"] = "recording"
    candidate_id: str | None = Field(None, max_length=100)
    automatic: bool = False


def find(db, key):
    entry = db.get(TrackMetadata, key)
    if entry is None:
        raise HTTPException(404, "Musique encore en attente de collecte.")
    return entry


@router.get("")
def metadata(
    request: Request,
    db: Db,
    artist: str = Query("", max_length=300),
    title: str = Query(..., min_length=1, max_length=500),
    exclusions: str = Query("", max_length=12000),
):
    video_visible(request, db, artist, title)
    entry = db.get(TrackMetadata, identity(artist, title))
    if entry is None:
        return {
            "track_id": identity(artist, title),
            "status": "pending",
            "lyrics_status": "pending",
            "lyrics": None,
            "manual": False,
        }
    video_visible(request, db, entry.artist, entry.title)
    result = {**public_metadata(entry), "lyrics": entry.lyrics}
    artwork = (entry.attempts or {}).get("artwork", {})
    if (
        artwork.get("status") == "matched"
        and cover_link(artwork.get("cover_url")) == result["cover_url"]
        and not safe_url((entry.selected or {}).get("cover_url"))
    ):
        result["artwork"] = {
            key: artwork.get(key) for key in ("score", "threshold", "provider", "url")
        }
    return result


@router.get("/{key}/radio")
def radio_history(
    key: str,
    request: Request,
    db: Db,
    exclusions: str = Query("", max_length=12000),
    station_id: int | None = Query(None, ge=1),
    station_ids: str = Query("", max_length=2000),
    since: datetime | None = None,
    until: datetime | None = None,
):
    if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        raise HTTPException(422, "Identifiant de titre invalide.")
    entry = db.get(TrackMetadata, key)
    recording = entry or db.scalar(select(Play).where(Play.track_id == key).limit(1))
    if recording:
        ensure_visible(request, db, recording.artist, recording.title)
    try:
        filters = ExploreFilters(
            track_id=key,
            exclusions=exclusions,
            station_id=station_id,
            station_ids=station_ids,
            since=since,
            until=until,
        )
    except ValueError as error:
        raise HTTPException(422, "Filtres d’historique invalides.") from error
    where = conditions(filters, unicode=db.get_bind().dialect.name == "sqlite")
    total, stations, first, last = db.execute(
        select(
            func.count(),
            func.count(func.distinct(Play.station_id)),
            func.min(Play.detected_at),
            func.max(Play.detected_at),
        )
        .select_from(Play)
        .join(Station)
        .where(*where)
    ).one()
    recent = db.execute(
        select(Station.name, Play.detected_at)
        .select_from(Play)
        .join(Station)
        .where(*where)
        .order_by(Play.detected_at.desc(), Play.id.desc())
        .limit(3)
    ).all()
    return {
        "detections": total,
        "stations": stations,
        "first_at": first.replace(tzinfo=UTC) if first else None,
        "last_at": last.replace(tzinfo=UTC) if last else None,
        "recent": [
            {"station_name": name, "detected_at": at.replace(tzinfo=UTC)} for name, at in recent
        ],
    }


@router.get("/spotify-match", dependencies=[Depends(require_admin)])
async def spotify_match(
    db: Db,
    artist: str = Query("", max_length=300),
    title: str = Query(..., min_length=1, max_length=500),
):
    # Only resolve titles already in the catalogue, rather than expose a search proxy.
    def stored():
        entry = db.get(TrackMetadata, identity(artist, title))
        if entry is None:
            return {"status": "pending", "track": None}
        selected = entry.selected or {}
        db.commit()  # Release the connection before provider I/O.
        if selected.get("provider") == "spotify" and safe_url(selected.get("url")):
            return {"status": "found", "track": selected}
        return None

    known = await asyncio.to_thread(stored)
    if known is not None:
        return known
    from app.services.spotify import first_result

    return await first_result(artist, title)


@router.post("/{key}/search", dependencies=[Depends(require_admin)])
async def search(key: str, payload: Search, db: Db):
    from app.services.providers import ProviderNotConfigured, search_recordings, suggest_lyrics

    if payload.page != 1 and payload.provider not in {"musicbrainz", "lastfm"}:
        raise HTTPException(422, "Ce fournisseur ne propose pas de pagination.")
    result = {"page": payload.page, "has_more": False}

    def exists():
        find(db, key)
        db.commit()  # Release the connection before provider I/O.

    await asyncio.to_thread(exists)
    try:
        async with httpx.AsyncClient(
            timeout=12, headers={"User-Agent": "RadioTracker/0.1"}
        ) as client:
            if payload.provider in {"musicbrainz", "lastfm"}:
                result = await search_recordings(
                    client,
                    payload.provider,
                    payload.artist,
                    payload.title,
                    payload.page,
                    payload.limit,
                )
                candidates = result["candidates"]
            elif payload.provider == "lyricsovh":
                candidates = await suggest_lyrics(client, payload.artist, payload.title)
            elif payload.provider == "lrclib":
                candidates = await search_lyrics(client, payload.artist, payload.title)
            else:
                candidates = await search_provider(
                    client, payload.provider, payload.artist, payload.title
                )
    except ProviderNotConfigured as error:
        raise HTTPException(503, str(error)) from None
    except httpx.HTTPStatusError as error:
        if payload.provider == "spotify" and error.response.status_code == 403:
            raise HTTPException(
                502,
                "Spotify refuse l’accès au catalogue pour cette application. "
                "Choisissez un autre fournisseur.",
            ) from error
        if payload.provider == "lastfm" and error.response.status_code == 403:
            raise HTTPException(
                502,
                "Last.fm refuse la recherche de titres avec cette clé API "
                "(abonnement Pro requis ou clé invalide). Choisissez un autre fournisseur.",
            ) from error
        raise HTTPException(502, "Fournisseur indisponible, réessayez plus tard.") from error
    except (httpx.HTTPError, ValueError, KeyError, TypeError, TimeoutError) as error:
        raise HTTPException(502, "Fournisseur indisponible, réessayez plus tard.") from error

    def store():
        entry = find(db, key)
        db.refresh(entry)
        if payload.provider in {"lrclib", "lyricsovh"}:
            entry.lyrics_candidates = candidates
        else:
            entry.candidates = candidates
        entry.revision += 1
        # A human is reviewing this track; the worker must not overwrite the choice.
        entry.manual = True
        db.commit()
        return {
            **result,
            "candidates": candidates,
            "revision": entry.revision,
            "candidate_completions": candidate_completions(entry),
        }

    return await asyncio.to_thread(store)


@router.post("/{key}/correction", dependencies=[Depends(require_admin)])
def correct(key: str, payload: Correction, db: Db):
    entry = find(db, key)
    entry.revision += 1
    if payload.automatic:
        entry.manual = False
        entry.automatic_done = False
        entry.attempts = (
            {"complements": {"status": "pending", "providers": {}}} if entry.selected else {}
        )
        # Retain a validated recording but retry unresolved lyrics.
        if not entry.selected:
            entry.status = "pending"
            entry.candidates = []
        if not entry.lyrics:
            entry.lyrics_status = "pending"
        entry.retry_at = datetime.now(UTC)
    elif payload.target == "lyrics":
        choices = [c for c in entry.lyrics_candidates if c["id"] == payload.candidate_id]
        if payload.candidate_id and not choices:
            raise HTTPException(422, "Paroles absentes des propositions recherchées.")
        if choices and not any(choices[0].get(k) for k in ("plain", "synced", "instrumental")):
            raise HTTPException(
                422, "Chargez les paroles de cette proposition avant de les choisir."
            )
        entry.lyrics = choices[0] if choices else None
        entry.lyrics_status = "matched" if choices else "rejected"
        entry.manual = True
    else:
        choices = [
            c
            for c in entry.candidates
            if f"{c['provider']}:{c['provider_id']}" == payload.candidate_id
        ]
        if payload.candidate_id and not choices:
            raise HTTPException(422, "Morceau absent des propositions recherchées.")
        entry.selected = choices[0] if choices else None
        entry.lyrics = None  # Lyrics for a different recording must be checked again.
        entry.lyrics_candidates = []
        entry.lyrics_status = "pending"
        entry.primary_genre = ((entry.selected or {}).get("genres") or [None])[0]
        entry.provider = entry.selected["provider"] if entry.selected else entry.provider
        entry.status = "matched" if choices else "rejected"
        entry.manual = True
    db.commit()
    from app.metrics_api import invalidate_metrics
    from app.services.explorer import invalidate_explorer

    invalidate_metrics()
    invalidate_explorer()
    return {
        **public_metadata(entry),
        "lyrics": entry.lyrics,
        "revision": entry.revision,
        "candidate_completions": candidate_completions(entry),
        **({"relaunch": "complement" if entry.selected else "search"} if payload.automatic else {}),
    }


class CandidateCompletion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate_id: str = Field(min_length=1, max_length=100)
    revision: int = Field(ge=0)


@router.post("/{key}/complete-candidate", dependencies=[Depends(require_admin)])
def complete_candidate(key: str, payload: CandidateCompletion, db: Db):
    entry = find(db, key)
    db.refresh(entry)
    if entry.revision != payload.revision:
        raise HTTPException(
            409, "La fiche a changé. Rouvrez-la avant de compléter les informations."
        )
    if not entry.selected:
        raise HTTPException(409, "Choisissez une version avant de compléter ses informations.")
    candidate = next(
        (
            c
            for c in entry.candidates
            if f"{c['provider']}:{c['provider_id']}" == payload.candidate_id
        ),
        None,
    )
    if candidate is None:
        raise HTTPException(422, "Morceau absent des propositions recherchées.")
    completed, filled = complete_from_candidate(entry.selected, candidate)
    if filled:
        changed = db.execute(
            update(TrackMetadata)
            .where(TrackMetadata.id == key, TrackMetadata.revision == payload.revision)
            .values(
                selected=completed,
                revision=payload.revision + 1,
                manual=True,
                primary_genre=(completed.get("genres") or [None])[0],
            )
            .execution_options(synchronize_session=False)
        )
        if changed.rowcount != 1:
            db.rollback()
            raise HTTPException(409, "La fiche a changé. Rouvrez-la.")
        db.commit()
        db.refresh(entry)
        from app.metrics_api import invalidate_metrics
        from app.services.explorer import invalidate_explorer

        invalidate_metrics()
        invalidate_explorer()
    return {
        **public_metadata(entry),
        "revision": entry.revision,
        "candidate_completions": candidate_completions(entry),
        "completion": {"status": "matched" if filled else "unchanged", "filled": filled},
    }


def candidate_response(entry, lyrics=False):
    return {
        "candidates": entry.lyrics_candidates if lyrics else entry.candidates,
        "revision": entry.revision,
        "candidate_completions": candidate_completions(entry),
    }


def save_candidate_update(db, key, revision, values):
    changed = db.execute(
        update(TrackMetadata)
        .where(TrackMetadata.id == key, TrackMetadata.revision == revision)
        .values(**values, revision=revision + 1, manual=True)
        .execution_options(synchronize_session=False)
    )
    if changed.rowcount != 1:
        db.rollback()
        raise HTTPException(409, "Les propositions ont changé. Rouvrez la fiche.")
    db.commit()
    entry = find(db, key)
    db.refresh(entry)
    return entry


@router.post("/{key}/candidate-artwork", dependencies=[Depends(require_admin)])
async def candidate_artwork(key: str, payload: CandidateCompletion, db: Db):
    from copy import deepcopy

    from app.services.providers import cover_art

    def proposal():
        entry = find(db, key)
        db.refresh(entry)
        if entry.revision != payload.revision:
            raise HTTPException(409, "Les propositions ont changé. Rouvrez la fiche.")
        candidates = deepcopy(entry.candidates)
        candidate = next(
            (
                c
                for c in candidates
                if f"{c['provider']}:{c['provider_id']}" == payload.candidate_id
            ),
            None,
        )
        if (
            not candidate
            or candidate.get("provider") != "musicbrainz"
            or not candidate.get("release_id")
        ):
            raise HTTPException(
                422, "Aucune édition MusicBrainz exploitable pour cette proposition."
            )
        if candidate.get("cover_url") or candidate.get("cover_status") == "not_found":
            return None, {
                **candidate_response(entry),
                "artwork_status": candidate.get("cover_status", "matched"),
            }
        db.commit()
        return (candidates, candidate), None

    found, known = await asyncio.to_thread(proposal)
    if known is not None:
        return known
    candidates, candidate = found
    references = candidate.get("releases") or [
        {
            "id": candidate["release_id"],
            "title": candidate.get("album"),
            "date": candidate.get("release_date"),
        }
    ]
    result = {"status": "not_found", "cover_url": None}
    async with httpx.AsyncClient(timeout=12) as client:
        for reference in references[:3]:
            result = await cover_art(client, reference["id"])
            if result["status"] == "matched":
                candidate.update(
                    release_id=reference["id"],
                    album=reference.get("title"),
                    release_date=reference.get("date"),
                )
                break
            if result["status"] == "error":
                break
    candidate["cover_status"] = result["status"]
    candidate["cover_url"] = result["cover_url"]

    def store():
        entry = save_candidate_update(db, key, payload.revision, {"candidates": candidates})
        return {**candidate_response(entry), "artwork_status": result["status"]}

    return await asyncio.to_thread(store)


@router.post("/{key}/candidate-lyrics", dependencies=[Depends(require_admin)])
async def candidate_lyrics(key: str, payload: CandidateCompletion, db: Db):
    from copy import deepcopy

    from app.services.providers import load_lyrics

    def proposal():
        entry = find(db, key)
        db.refresh(entry)
        if entry.revision != payload.revision:
            raise HTTPException(409, "Les propositions ont changé. Rouvrez la fiche.")
        candidates = deepcopy(entry.lyrics_candidates)
        candidate = next((c for c in candidates if c["id"] == payload.candidate_id), None)
        if not candidate or candidate.get("provider") != "lyricsovh":
            raise HTTPException(422, "Suggestion lyrics.ovh introuvable.")
        if candidate.get("plain") or candidate.get("lyrics_status") == "not_found":
            return None, {
                **candidate_response(entry, lyrics=True),
                "lyrics_status": candidate.get("lyrics_status", "matched"),
            }
        db.commit()
        return (candidates, candidate), None

    found, known = await asyncio.to_thread(proposal)
    if known is not None:
        return known
    candidates, candidate = found
    async with httpx.AsyncClient(timeout=12) as client:
        completed = await load_lyrics(client, candidate)
    candidates = [completed if c["id"] == payload.candidate_id else c for c in candidates]

    def store():
        entry = save_candidate_update(db, key, payload.revision, {"lyrics_candidates": candidates})
        return {
            **candidate_response(entry, lyrics=True),
            "lyrics_status": completed["lyrics_status"],
        }

    return await asyncio.to_thread(store)


@router.post("/{key}/complete", dependencies=[Depends(require_admin)])
async def complete_metadata(key: str, db: Db):
    from copy import deepcopy

    from app.metrics_api import invalidate_metrics
    from app.services.catalog_completion import complete_missing
    from app.services.explorer import invalidate_explorer

    def chosen():
        entry = find(db, key)
        if not entry.selected:
            raise HTTPException(
                409, "Validez un enregistrement avant de compléter ses informations."
            )
        db.commit()
        return deepcopy(entry.selected), entry.revision

    selected, revision = await asyncio.to_thread(chosen)
    async with httpx.AsyncClient(timeout=12, headers={"User-Agent": "RadioTracker/0.1"}) as client:
        completed, attempt = await complete_missing(client, selected)

    def store():
        entry = find(db, key)
        db.refresh(entry)
        if entry.revision != revision:
            raise HTTPException(409, "La fiche a changé pendant la recherche. Rouvrez-la.")
        attempts = {**entry.attempts, "complement": attempt}
        changed = db.execute(
            update(TrackMetadata)
            .where(TrackMetadata.id == key, TrackMetadata.revision == revision)
            .values(
                selected=completed,
                attempts=attempts,
                revision=revision + 1,
                primary_genre=(completed.get("genres") or [None])[0],
            )
            .execution_options(synchronize_session=False)
        )
        if changed.rowcount != 1:
            db.rollback()
            raise HTTPException(409, "La fiche a changé pendant la recherche. Rouvrez-la.")
        db.commit()
        db.refresh(entry)
        invalidate_metrics()
        invalidate_explorer()
        return {**public_metadata(entry), "completion": attempt}

    return await asyncio.to_thread(store)


_preview_cache = OrderedDict()


@router.get("/{key}/preview")
async def preview(key: str, request: Request, db: Db):
    def selected_version():
        entry = find(db, key)
        video_visible(request, db, entry.artist, entry.title)
        selected = dict(entry.selected or {})
        db.commit()
        return entry.artist, entry.title, selected

    # SQLite reads run in a worker thread, never on the event loop.
    artist, title, selected = await asyncio.to_thread(selected_version)
    if not selected:
        raise HTTPException(404, "Aucune version validée.")
    result = await recording_preview(selected)
    await asyncio.to_thread(video_visible, request, db, artist, title)
    return result


@router.get("/{key}/candidates/{candidate_id}/preview", dependencies=[Depends(require_admin)])
async def candidate_preview(key: str, candidate_id: str, db: Db):
    def proposal():
        entry = find(db, key)
        candidate = next(
            (
                dict(c)
                for c in entry.candidates
                if f"{c['provider']}:{c['provider_id']}" == candidate_id
            ),
            None,
        )
        if candidate is None:
            raise HTTPException(404, "Morceau absent des propositions recherchées.")
        db.commit()  # Do not hold a database connection while refreshing the URL.
        return candidate

    candidate = await asyncio.to_thread(proposal)
    return await recording_preview(candidate)


async def recording_preview(selected):
    preview_source = selected.get("preview_source") or selected
    provider, provider_id = preview_source["provider"], preview_source["provider_id"]
    preview_provider = (selected.get("field_sources") or {}).get("preview_url")
    # A missing primary excerpt can have been supplied by a different catalogue.
    external_preview = preview_provider and preview_provider != provider
    cache_key = (
        provider,
        provider_id,
        selected.get("preview_url") if external_preview else None,
    )
    cached = _preview_cache.get(cache_key)
    url = cached[1] if cached and cached[0] > monotonic() else None
    if not url:
        if provider == "deezer" and provider_id.isdigit() and not external_preview:
            try:
                async with httpx.AsyncClient(timeout=12) as client:
                    data = await fetch_json(client, f"https://api.deezer.com/track/{provider_id}")
                url = safe_url(data.get("preview"))
            except (httpx.HTTPError, ValueError, TimeoutError) as error:
                raise HTTPException(502, "Extrait temporairement indisponible.") from error
        else:
            url = safe_url(selected.get("preview_url"))
        if not url:
            raise HTTPException(404, "Aucun extrait pour cette version.")
        _preview_cache[cache_key] = (monotonic() + 60, url)
        _preview_cache.move_to_end(cache_key)
        while len(_preview_cache) > 128:
            _preview_cache.popitem(last=False)
    return RedirectResponse(url, headers={"Cache-Control": "no-store"})
