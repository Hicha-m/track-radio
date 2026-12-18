"""Serve the station image found by the worker; requests never fetch station websites."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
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


@router.get("/{station_id}/artwork")
def station_artwork(station_id: int, db: Annotated[Session, Depends(get_db)]):
    station = db.get(Station, station_id)
    if station is None:
        raise HTTPException(404, "Radio inconnue.", headers=MISSING)
    logo = directory_logo(station.slug)
    if logo:
        return RedirectResponse(logo, headers={"Cache-Control": "public, max-age=86400"})
    site = official_site(station)
    if not site:
        raise HTTPException(404, "Site officiel non configuré.", headers=MISSING)
    found = db.get(StationArtwork, station_id)
    if found is None or found.site != site or not found.image_url:
        # Unknown yet or unavailable: the worker checks it; the page keeps its fallback.
        raise HTTPException(404, "Image officielle indisponible.", headers=MISSING)
    return RedirectResponse(found.image_url, headers={"Cache-Control": "public, max-age=86400"})
