"""Helpers shared by integration and acceptance tests."""

import asyncio
import json
from contextlib import contextmanager

import httpx

ORIGIN = {"Origin": "https://testserver"}


@contextmanager
def admin(client):
    """An administrator session with its CSRF headers."""
    from app.admin_sessions import _attempts

    _attempts.clear()
    login = client.post(
        "/api/admin/login",
        json={"token": "test-admin-token"},
        headers={**ORIGIN, "X-Admin-Login": "1"},
    )
    assert login.status_code == 200
    yield {**ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}
    client.post("/api/admin/logout", json={}, headers=ORIGIN)


def station(factory, slug="radio-test"):
    """A JSON station whose metadata the collector reads at /now.json."""
    from app.models import Station

    with factory() as db:
        row = Station(
            name=f"Radio {slug}",
            slug=slug,
            stream_url=f"https://{slug}.example.test/live",
            source_type="json",
            metadata_url=f"https://{slug}.example.test/now.json",
            json_artist_path="now.artist",
            json_title_path="now.title",
        )
        db.add(row)
        db.commit()
        db.expunge(row)
        return row


def collect(radio, artist, title, body=None):
    """One poll by the collector's own code; the station's site is a stub."""
    from app import worker

    def site(request):
        if request.url.path == "/now.json":
            content = body if body is not None else {"now": {"artist": artist, "title": title}}
            data = content.encode() if isinstance(content, str) else json.dumps(content).encode()
            return httpx.Response(200, stream=httpx.ByteStream(data))
        return httpx.Response(404, stream=httpx.ByteStream(b""))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(site)) as client:
            return await worker.collect_station(radio, client)

    return asyncio.run(run())


def open_page(page, path):
    """Follow the visible navigation: sidebar on a computer, bottom tabs on a phone."""
    link = page.locator(f'.sidebar a[href="{path}"]:visible, .tabbar a[href="{path}"]:visible')
    if not link.count() and path == "/recherche":
        page.locator(".search-shortcut").click()
        link = page.locator('.music-search-dialog a[href="/recherche"]')
    elif not link.count() and "/admin" in page.url:
        page.locator('.side-nav a[href="/"]:visible, .tabbar a[href="/"]:visible').click()
        page.wait_for_url(lambda url: "/admin" not in url)
        return open_page(page, path)
    elif not link.count():
        page.locator('.tabbar a[href="/classement"]').click()
        link = page.locator(f'#page-content a[href="{path}"]')
    link.first.click()


def play_station(page, index=1):
    """Start a station from its own page, then come back to the ranking: playback goes on."""
    page.evaluate("window.RadioNavigation.go('/radios')")
    page.locator(f'.station-play[data-id="{index}"]').click()
    page.evaluate("window.RadioNavigation.go('/classement')")
    page.locator("#chart-list[aria-busy=false]").wait_for(state="attached")


def set_volume(page, value):
    """The slider is hidden on a phone, where the device's own buttons set the volume."""
    page.locator("#player-volume").evaluate(
        "(e, value) => { e.value = value; e.dispatchEvent(new Event('input')); }", value
    )
