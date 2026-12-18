"""Discover official station images off the request path and persist the result."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import select

from app.models import Station, StationArtwork
from app.services.catalog import safe_url
from app.services.network import metadata_client, validate_url

logger = logging.getLogger(__name__)
FOUND_FOR = timedelta(days=7)
MISSING_FOR = timedelta(hours=6)
# Explicit station logos supplied by the directory, rather than editorial og:images.
DIRECTORY_LOGOS = {
    "europe2": "europe-2",
    "nrj": "nrj-france",
    "rfm": "rfm",
    "mouv": "mouv",
    "fip": "fip",
}
DIRECTORY = "https://cdn.instant.audio/images/logos/ecouterradioenligne-com/"


def directory_logo(slug):
    return DIRECTORY + DIRECTORY_LOGOS[slug] + ".png" if slug in DIRECTORY_LOGOS else None


def official_site(station):
    return station.website_url or station.metadata_url


def image_from_html(html, base):
    soup = BeautifulSoup(html, "html.parser")
    for selector, attribute in (
        ('meta[property="og:image"]', "content"),
        ('meta[name="twitter:image"]', "content"),
        ('link[rel="apple-touch-icon"]', "href"),
        ('link[rel="icon"]', "href"),
    ):
        node = soup.select_one(selector)
        if node and node.get(attribute):
            value = safe_url(urljoin(base, node[attribute]))
            if value:
                try:
                    validate_url(value)
                    return value
                except ValueError:
                    continue
    return None


async def discover_image(client, site):
    async with asyncio.timeout(12):
        async with client.stream("GET", site) as response:
            response.raise_for_status()
            if "html" not in response.headers.get("content-type", ""):
                return None
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk[: 256 * 1024 - len(body)])
                # Head metadata comes first; never download an unbounded page.
                if len(body) >= 256 * 1024:
                    break
            return image_from_html(bytes(body[: 256 * 1024]), str(response.url))


def due(factory, now):
    """Stations whose image is unknown, outdated, or whose site changed."""
    with factory() as db:
        known = {row.station_id: row for row in db.scalars(select(StationArtwork))}
        result = []
        for station in db.scalars(select(Station).order_by(Station.id)):
            site = official_site(station)
            if not site or station.slug in DIRECTORY_LOGOS:
                continue
            row = known.get(station.id)
            checked = row.checked_at.replace(tzinfo=UTC) if row else None
            if (
                row is None
                or row.site != site
                or now - checked > (FOUND_FOR if row.image_url else MISSING_FOR)
            ):
                result.append((station.id, site))
        return result


def store(factory, station_id, site, image, now):
    with factory() as db:
        row = db.get(StationArtwork, station_id) or StationArtwork(station_id=station_id)
        row.site, row.image_url, row.checked_at = site, image, now
        db.add(row)
        db.commit()


async def refresh(factory, client=None, now=None):
    """Check due stations one at a time; a failure is retried after MISSING_FOR."""
    now = now or datetime.now(UTC)
    pending = await asyncio.to_thread(due, factory, now)
    if not pending:
        return 0
    async with metadata_client() if client is None else _borrowed(client) as session:
        for station_id, site in pending:
            try:
                image = await discover_image(session, site)
            except (httpx.HTTPError, ValueError, TimeoutError):
                image = None
            await asyncio.to_thread(store, factory, station_id, site, image, now)
    return len(pending)


class _borrowed:
    def __init__(self, client):
        self.client = client

    async def __aenter__(self):
        return self.client

    async def __aexit__(self, *_):
        return False


async def loop(factory):
    while True:
        try:
            await refresh(factory)
        except Exception:
            logger.warning("Découverte des images de radio indisponible ; nouvel essai plus tard")
        await asyncio.sleep(600)
