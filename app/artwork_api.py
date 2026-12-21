"""Serve the station image found by the worker; requests never fetch station websites."""

from threading import Lock
from time import monotonic
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Station, StationArtwork
from app.services.station_artwork import (  # noqa: F401 - public helpers kept importable here
    directory_logo,
    discover_image,
    image_from_html,
    official_site,
)

router = APIRouter(prefix="/api/stations")
MISSING = {"Cache-Control": "public, max-age=300"}
StationId = Annotated[int, Path(ge=1, le=2**63 - 1)]


# Station images change at most every few hours (the worker checks them): one lookup
# per station and 5 minutes serves every visitor, eight requests per home page.
_answers = {}
_answers_lock = Lock()
KEEP_SECONDS = 300


@router.get("/{station_id}/artwork")
def station_artwork(station_id: StationId, db: Annotated[Session, Depends(get_db)]):
    with _answers_lock:
        cached = _answers.get(station_id)
    if cached is None or cached[0] <= monotonic():
        cached = (monotonic() + KEEP_SECONDS, _answer(station_id, db))
        with _answers_lock:
            _answers[station_id] = cached
            while len(_answers) > 1024:
                _answers.pop(next(iter(_answers)))
    status, target = cached[1]
    if status == 302:
        return RedirectResponse(target, headers={"Cache-Control": "public, max-age=86400"})
    raise HTTPException(404, target, headers=MISSING)


def _answer(station_id, db):
    station = db.get(Station, station_id)
    if station is None:
        return 404, "Radio inconnue."
    logo = directory_logo(station.slug)
    if logo:
        return 302, logo
    site = official_site(station)
    if not site:
        return 404, "Site officiel non configuré."
    found = db.get(StationArtwork, station_id)
    if found is None or found.site != site or not found.image_url:
        # Unknown yet or unavailable: the worker checks it; the page keeps its fallback.
        return 404, "Image officielle indisponible."
    return 302, found.image_url
