import hashlib
import json
import os
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Annotated
from urllib.parse import quote

import anyio.to_thread
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.orm import Session

from app.admin_api import router as admin_router
from app.admin_api import session_router
from app.admin_sessions import current_session
from app.artwork_api import router as artwork_router
from app.assets import application_bundle
from app.catalog_api import router as catalog_router
from app.client_address import RateLimitMiddleware
from app.config import settings
from app.database import INTERACTIVE_POOL, engine, get_db, get_explore_db
from app.discover_api import router as discover_router
from app.export_api import router as export_router
from app.i18n import CATALOGUES, language, translate
from app.loading_profile import LoadingProfileMiddleware, instrument
from app.metrics_api import router as metrics_router
from app.models import Play, Station, TrackMetadata
from app.playlist_api import router as playlist_router
from app.schemas import PlayOut, StationOut, StatsOut
from app.security import SecurityMiddleware
from app.services.catalog import attach_metadata
from app.services.exclusions import canonical_exclusions, exclusion_conditions, global_revision
from app.services.explorer import ExploreFilters, explore
from app.services.station_now_playing import StationNowFilters
from app.services.stats import cached_top
from app.visitor_cache import SharedValues, VisitorCacheMiddleware

instrument(engine)
# As many requests at once as interactive connections: beyond that, threads only wait
# for a connection and contend for the interpreter (measured with 100 varied visitors).
WORKER_THREADS = INTERACTIVE_POOL["pool_size"] + INTERACTIVE_POOL["max_overflow"]


@asynccontextmanager
async def lifespan(_app):
    anyio.to_thread.current_default_thread_limiter().total_tokens = WORKER_THREADS
    yield


app = FastAPI(title="Radio Tracker", version="0.1.0", lifespan=lifespan)
# Innermost: shared answers still pass through the limits and security headers below.
app.add_middleware(VisitorCacheMiddleware)
app.add_middleware(LoadingProfileMiddleware)
app.add_middleware(SecurityMiddleware)
app.add_middleware(RateLimitMiddleware)
app.include_router(catalog_router)
app.include_router(session_router)
app.include_router(admin_router)
app.include_router(export_router)
app.include_router(playlist_router)
app.include_router(artwork_router)
app.include_router(discover_router)
app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")
BUNDLE = application_bundle()
ASSET_VERSION = hashlib.sha256(
    b"".join(
        p.read_bytes()
        for p in sorted([*Path("app/static").glob("*"), *Path("app/locales").glob("*.json")])
        if p.is_file()
    )
    + BUNDLE
).hexdigest()[:12]
SERVICE_WORKER = (
    Path("app/static/service-worker.js").read_text().replace("__ASSET_VERSION__", ASSET_VERSION)
)
DbSession = Annotated[Session, Depends(get_db)]
# SQLite integers are 64-bit: a larger identifier is invalid input, not a server error.
StationId = Annotated[int, Query(ge=1, le=2**63 - 1)]
ExploreSession = Annotated[Session, Depends(get_explore_db)]


@app.exception_handler(SQLAlchemyTimeoutError)
def database_saturated(_request: Request, _error: SQLAlchemyTimeoutError):
    # Every connection is busy: answer quickly rather than queue behind slow work.
    return JSONResponse(
        {"detail": "Service momentanément saturé, réessayez dans quelques secondes."},
        status_code=503,
        headers={"Retry-After": "2", "Cache-Control": "no-store"},
    )


@app.exception_handler(OperationalError)
def database_interrupted(_request: Request, error: OperationalError):
    message = str(getattr(error, "orig", error)).lower()
    if "interrupted" not in message and "locked" not in message:
        raise error
    return JSONResponse(
        {"detail": "Calcul trop long pour être servi maintenant, réessayez plus tard."},
        status_code=503,
        headers={"Retry-After": "5", "Cache-Control": "no-store"},
    )


@app.get("/assets/application.js")
def javascript_bundle():
    return Response(
        BUNDLE,
        media_type="text/javascript",
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
        },
    )


@app.get("/manifest.webmanifest")
def web_manifest():
    return FileResponse(
        "app/static/manifest.webmanifest",
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/service-worker.js")
def service_worker():
    # Served from the root: a worker only controls the pages below its own address.
    return Response(
        SERVICE_WORKER, media_type="text/javascript", headers={"Cache-Control": "no-cache"}
    )


@app.get("/api/stats/prepared")
def prepared_top(
    db: DbSession,
    period: Annotated[str, Query(pattern="^(1|7|30|all)$")] = "7",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    exclusions: Annotated[str, Query(max_length=12000)] = "",
    station_id: StationId | None = None,
    station_ids: Annotated[str, Query(max_length=2000)] = "",
):
    from app.services.station_selection import station_ids as parse_stations

    try:
        hidden, selected = canonical_exclusions(exclusions), parse_stations(station_ids)
    except ValueError:
        raise HTTPException(422, "Filtres de classement invalides.") from None
    result = prepared_snapshot(db, period, limit, hidden, station_id, selected)
    if result is None:
        return JSONResponse(
            {"status": "preparing"},
            status_code=503,
            headers={"Retry-After": "2", "Cache-Control": "no-store"},
        )
    return Response(plain_json(result), media_type="application/json")


_served = OrderedDict()
_served_lock = Lock()


def prepared_snapshot(db, period, limit=20, hidden="", station_id=None, selected=()):
    """The prepared view with its catalogue data; the last one served if SQL is too slow.

    On a saturated server an interrupted read would otherwise answer 503 and the page
    show « Classement indisponible »; the previous view, flagged stale, is better."""
    from app.services.prepared_rankings import read

    key = (period, limit, hidden, station_id, tuple(selected))
    # Computed once per publication and view, then kept in memory: a slow disk may
    # take more than the interactive budget for it, never on the following reads.
    db.rollback()
    db.info["deadline"] = monotonic() + settings.sql_heavy_seconds
    try:
        result = read(db, period, limit, hidden, station_id, selected)
        if result is None:
            return None
        response = {**result, "items": attach_metadata(db, result["items"], shared=True)}
    except (OperationalError, SQLAlchemyTimeoutError):
        db.rollback()
        with _served_lock:
            previous = _served.get(key)
        if previous is None:
            raise
        return {**previous, "stale": True}
    with _served_lock:
        _served[key] = response
        _served.move_to_end(key)
        while len(_served) > 256:
            _served.popitem(last=False)
    return response


def plain_json(value):
    """JSON of dictionaries, lists and dates: as FastAPI writes them, several times faster."""
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), default=lambda date: date.isoformat()
    )


def initial_chart(request: Request, db: Session, station_ids, main_ids):
    """The ranking a first visit shows, in the page itself: no wait for a second request.

    Personal exclusions live in the browser, which then asks the API as before."""
    from app.services.station_selection import station_ids as parse_stations

    params = request.query_params
    days = params.get("days") if params.get("days") in ("1", "7", "30", "all") else "7"
    try:
        wanted = set(parse_stations(params.get("station_ids") or params.get("station_id") or ""))
    except ValueError:
        wanted = set()
    selected = sorted(wanted.intersection(station_ids))
    if not selected and len(main_ids) < len(station_ids) and "toutes" not in params:
        # Skyrock's local antennas broadcast the same songs: Skyrock counts once.
        selected = sorted(main_ids)
    key = (days, 20, "", selected[0] if len(selected) == 1 else None)
    key += (tuple(selected) if len(selected) > 1 else (),)
    with _served_lock:
        served = _served.get(key)
    if served is not None:
        # The page never waits for a new computation: the browser refreshes the
        # ranking right after, from the API.
        return {"days": days, "stations": [str(i) for i in selected], "snapshot": served}
    try:
        snapshot = prepared_snapshot(
            db,
            days,
            20,
            "",
            selected[0] if len(selected) == 1 else None,
            tuple(selected) if len(selected) > 1 else (),
        )
    except (OperationalError, SQLAlchemyTimeoutError):
        # The page never waits for the ranking: the browser will ask the API.
        db.rollback()
        snapshot = None
    if snapshot is None:
        return None
    return {"days": days, "stations": [str(i) for i in selected], "snapshot": snapshot}


@app.get("/health")
def health(db: DbSession):
    db.execute(select(1))
    return {"status": "ok"}


@app.get("/api/version")
def version():
    return {"revision": os.getenv("APP_REVISION", "development"), "assets": ASSET_VERSION}


@app.get("/api/exclusions/revision")
def exclusions_revision(db: DbSession):
    from fastapi.responses import JSONResponse

    return JSONResponse({"revision": global_revision(db)}, headers={"Cache-Control": "no-store"})


@app.get("/api/explore")
def explore_database(db: ExploreSession, filters: Annotated[ExploreFilters, Query()]):
    result = explore(db, filters)
    return {**result, "items": attach_metadata(db, result["items"])}


@app.get("/api/stations", response_model=list[StationOut])
def stations(db: DbSession):
    return list(db.scalars(select(Station).order_by(Station.name)))


@app.get("/api/stations/now-playing")
def station_now_playing(db: DbSession, filters: Annotated[StationNowFilters, Query()]):
    from app.services.station_now_playing import shared_now_playing

    return Response(
        plain_json(shared_now_playing(db, filters.exclusions, filters.station_id)),
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


def play_query(station_id: int | None, since: datetime | None, until: datetime | None):
    query = select(Play, Station.name).join(Station)
    if station_id:
        query = query.where(Play.station_id == station_id)
    if since:
        query = query.where(Play.detected_at >= since)
    if until:
        query = query.where(Play.detected_at < until)
    return query


@app.get("/api/plays", response_model=list[PlayOut])
def plays(
    db: DbSession,
    station_id: StationId | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    exclusions: Annotated[str, Query(max_length=12000)] = "",
):
    try:
        exclusions = canonical_exclusions(exclusions)
    except ValueError as error:
        raise HTTPException(422, "Liste de titres masqués invalide.") from error
    query = (
        play_query(station_id, since, until)
        .where(*exclusion_conditions(exclusions, db.get_bind().dialect.name == "sqlite"))
        .order_by(Play.detected_at.desc())
        .limit(limit)
    )
    rows = db.execute(query)
    enriched = attach_metadata(
        db,
        [
            PlayOut(
                id=play.id,
                station_id=play.station_id,
                station_name=name,
                artist=play.artist,
                title=play.title,
                detected_at=play.detected_at,
                last_seen_at=play.last_seen_at,
                source=play.source,
            ).model_dump()
            for play, name in rows
        ],
    )
    return [PlayOut(**row) for row in enriched]


@app.get("/api/stats/top", response_model=list[StatsOut])
def top_tracks(
    db: DbSession,
    station_id: StationId | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    exclusions: Annotated[str, Query(max_length=12000)] = "",
    station_ids: Annotated[str, Query(max_length=2000)] = "",
):
    from app.services.station_selection import station_ids as parse_stations

    try:
        selected_stations = parse_stations(station_ids)
    except ValueError as error:
        raise HTTPException(422, "Sélection de radios invalide.") from error
    try:
        exclusions = canonical_exclusions(exclusions)
    except ValueError as error:
        raise HTTPException(422, "Liste de titres masqués invalide.") from error
    try:
        period = ExploreFilters(since=since, until=until)
    except ValueError as error:
        raise HTTPException(422, "Période de classement invalide.") from error
    enriched = attach_metadata(
        db,
        [
            {"artist": a, "title": t, "plays": c}
            for a, t, c in cached_top(
                db, station_id, period.since, period.until, limit, exclusions, selected_stations
            )
        ],
    )
    return [StatsOut(**track) for track in enriched]


def parse_station_id(value: str | None) -> int | None:
    if value in (None, ""):
        return None
    try:
        result = int(value)
    except ValueError as error:
        raise HTTPException(status_code=422, detail="station_id doit être un entier.") from error
    if not 1 <= result <= 2**63 - 1:
        raise HTTPException(status_code=422, detail="station_id doit être un entier.")
    return result


@app.get("/", response_class=HTMLResponse)
@app.get("/classement", response_class=HTMLResponse)
@app.get("/ma-musique", response_class=HTMLResponse)
@app.get("/comparer", response_class=HTMLResponse)
@app.get("/radio", response_class=HTMLResponse)
@app.get("/recherche", response_class=HTMLResponse)
@app.get("/radios", response_class=HTMLResponse)
@app.get("/stats", response_class=HTMLResponse)
@app.get("/admin", response_class=HTMLResponse)
@app.get("/admin/dashboard", response_class=HTMLResponse)
@app.get("/admin/radios", response_class=HTMLResponse)
@app.get("/admin/diffusions", response_class=HTMLResponse)
@app.get("/admin/musique", response_class=HTMLResponse)
@app.get("/admin/exclusions", response_class=HTMLResponse)
@app.get("/admin/catalogue", response_class=HTMLResponse)
@app.get("/admin/workers", response_class=HTMLResponse)
def dashboard(
    request: Request,
    db: DbSession,
    station_id: str | None = None,
):
    path = request.url.path
    if path == "/" and not request.query_params.keys().isdisjoint(CHART_FILTERS):
        # The ranking was the home page: its shared links keep working.
        return RedirectResponse(f"/classement?{request.url.query}", status_code=307)
    if path.startswith("/admin"):
        authenticated = current_session(request, db) is not None
        if path != "/admin" and not authenticated:
            destination = path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse(f"/admin?next={quote(destination, safe='/')}", status_code=303)
        if path == "/admin" and authenticated:
            return RedirectResponse("/admin/dashboard", status_code=303)
    admin_titles = {
        "/admin/workers": ("Supervision", "Activité des workers et quota YouTube."),
        "/admin/dashboard": ("Tableau de bord", "La vue d’ensemble de votre administration."),
        "/admin/radios": ("Radios", "Pilotez la collecte de vos stations."),
        "/admin/diffusions": ("Diffusions", "Consultez et corrigez les passages collectés."),
        "/admin/catalogue": ("Catalogue", "Vérifiez et enrichissez les fiches musicales."),
        "/admin/musique": ("Musique ou pas ?", "Triez ce que les règles n’ont pas su trancher."),
        "/admin/exclusions": ("Exclusions", "Gérez les titres masqués et la blacklist globale."),
    }
    station_id = parse_station_id(station_id)
    # Everything but the ranking is the same for every visitor of a page.
    if path == "/radio" and (station_id is None or db.get(Station, station_id) is None):
        return RedirectResponse("/radios", status_code=303)
    key = (db.get_bind(), path, language(request), station_id)
    page = None if path.startswith("/admin") else _pages.get(key)
    if page is None:
        page = render_page(request, db, station_id, admin_titles.get(path, ("Connexion", "")))
        if not path.startswith("/admin"):
            _pages.put(key, page)
    before, after, station_ids, main_ids = page
    chart = (
        initial_chart(request, db, station_ids, main_ids) if path in ("/", "/classement") else None
    )
    return HTMLResponse(b"".join((before, chart_script(chart), after)))


_pages = SharedValues(seconds=5, kept=16)
# Written in dashboard.html where the ranking goes.
CHART_SLOT = "<!-- chart-initial -->"
CHART_FILTERS = {"station_id", "station_ids", "days"}


def chart_script(chart):
    if chart is None:
        return b""
    text = plain_json(chart)
    # As Jinja's tojson: nothing in a title can close the script element.
    for character in "<>&'":
        text = text.replace(character, f"\\u{ord(character):04x}")
    return f'<script id="chart-initial" type="application/json">{text}</script>'.encode()


def render_page(request, db, station_id, admin_title):
    """(HTML before the ranking, HTML after it, every station, the main stations)."""
    path = request.url.path
    stations_list = list(db.scalars(select(Station).order_by(Station.name)))
    home_stations = [s for s in stations_list if not s.slug.startswith("skyrock-")]
    html = templates.get_template("dashboard.html").render(
        {
            "request": request,
            "language": language(request),
            # French is the fallback already sent to every page: not written twice.
            "translations": {} if language(request) == "fr" else CATALOGUES[language(request)],
            "french_translations": CATALOGUES["fr"],
            "t": lambda key, **params: translate(key, language(request), **params),
            "stations": stations_list,
            "home_stations": home_stations,
            "station_id": station_id,
            "selected_station": db.get(Station, station_id) if station_id else None,
            "is_search": path == "/recherche",
            "page": path,
            "admin_title": admin_title[0],
            "admin_description": admin_title[1],
            "genres": list(
                db.scalars(
                    select(TrackMetadata.primary_genre)
                    .where(TrackMetadata.primary_genre.is_not(None))
                    .distinct()
                    .order_by(TrackMetadata.primary_genre)
                )
            )
            if path == "/recherche"
            else [],
            "asset_version": ASSET_VERSION,
        }
    )
    before, _, after = html.partition(CHART_SLOT)
    return (
        before.encode(),
        after.encode(),
        [s.id for s in stations_list],
        [s.id for s in home_stations],
    )


app.include_router(metrics_router)
