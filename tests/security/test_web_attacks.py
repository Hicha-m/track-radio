"""Common web attacks against the public site: they fail and change nothing."""

import json
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.models import Play, Station
from app.services.prepared_rankings import refresh

SCRIPT = "</script><script>alert(1)</script>"
IMAGE = '<img src=x onerror="alert(2)">'


@pytest.fixture
def hostile(db):
    """Station data is untrusted: titles carrying markup, as a hostile source would."""
    radio = Station(name=f"Radio {IMAGE}", slug="radio", stream_url="https://example.test")
    db.add(radio)
    db.flush()
    now = datetime.now(UTC)
    for title in (SCRIPT, IMAGE, "Normal"):
        db.add(
            Play(
                station_id=radio.id,
                artist=f"Artist {IMAGE}",
                title=title,
                detected_at=now - timedelta(minutes=1),
                last_seen_at=now,
                source="json",
                raw_metadata=title,
            )
        )
    db.commit()

    @contextmanager
    def sessions():
        yield db

    refresh(sessions, now)


@pytest.mark.parametrize("path", ["/?days=7", "/recherche", "/radios", "/stats", "/admin"])
def test_markup_from_stations_is_never_executable(client, hostile, path):
    page = client.get(path)
    assert page.status_code == 200
    assert "<script>alert(1)" not in page.text
    assert 'onerror="alert(2)"' not in page.text
    # The ranking embedded as JSON cannot close its script element.
    for block in re.findall(r"<script[^>]*>(.*?)</script>", page.text, re.S):
        assert "</" not in block


def test_the_embedded_ranking_still_carries_the_exact_titles(client, hostile):
    page = client.get("/?days=7")
    block = re.search(r'<script id="chart-initial"[^>]*>(.*?)</script>', page.text, re.S)
    titles = {item["title"] for item in json.loads(block.group(1))["snapshot"]["items"]}
    assert {SCRIPT, IMAGE} <= titles


@pytest.mark.parametrize(
    "payload",
    [
        "' OR '1'='1",
        "'; DROP TABLE plays; --",
        '" UNION SELECT admin_token FROM settings --',
        "%' AND 1=1 AND '%'='",
        "\\x00",
    ],
)
def test_sql_injection_in_every_search_field_changes_nothing(client, hostile, db, payload):
    before = db.scalar(select(func.count()).select_from(Play))
    for params in (
        {"q": payload},
        {"artist": payload},
        {"title": payload},
        {"genre": payload},
        {"q": payload, "view": "tracks"},
    ):
        response = client.get("/api/explore", params=params)
        assert response.status_code in {200, 422}, params
        if response.status_code == 200:
            assert response.json()["items"] == [], params
    assert db.scalar(select(func.count()).select_from(Play)) == before


@pytest.mark.parametrize(
    "path",
    [
        "/static/../app/config.py",
        "/static/%2e%2e/app/config.py",
        "/static/..%2fapp%2fconfig.py",
        "/static/%2e%2e%2f%2e%2e%2fetc%2fpasswd",
        "/static//etc/passwd",
        "/assets/../app/config.py",
    ],
)
def test_path_traversal_reads_no_file_outside_static(client, path):
    response = client.get(path)
    assert response.status_code in {400, 404, 405}
    assert "admin_token" not in response.text and "root:" not in response.text


def test_security_headers_on_pages_api_and_assets(client, hostile):
    for path in ("/", "/api/stats/prepared?period=7", "/static/logo.svg", "/api/version"):
        headers = client.get(path).headers
        policy = headers["content-security-policy"]
        assert "default-src 'self'" in policy and "frame-ancestors 'none'" in policy
        assert "form-action 'self'" in policy and "base-uri 'self'" in policy
        scripts = policy.split("script-src")[1]
        assert "object-src 'none'" in policy and "unsafe-inline" not in scripts
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["referrer-policy"] == "no-referrer"


def test_administration_answers_are_never_cached(client):
    for path in ("/api/admin/session", "/api/admin/exclusions", "/admin/dashboard"):
        response = client.get(path, follow_redirects=False)
        assert "no-store" in response.headers.get("cache-control", ""), path


def test_login_redirect_stays_on_the_site(client):
    for path in ("/admin/dashboard", "/admin/radios?next=https://evil.example"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303
        location = response.headers["location"]
        assert location.startswith("/admin?next=/") and "//" not in location.split("next=")[1][:2]


def test_oversized_and_unexpected_requests_are_refused(client):
    big = {"title": "x" * 9000}
    assert client.post("/api/admin/exclusions", json=big).status_code in {401, 403, 413}
    response = client.post("/api/admin/login", content=b"x" * 20000)
    assert response.status_code == 413
    for method in ("PUT", "DELETE", "PATCH"):
        assert client.request(method, "/api/stats/prepared").status_code == 405


def test_heavy_routes_are_rate_limited_per_visitor(client, monkeypatch):
    from app.client_address import _buckets
    from app.config import settings

    monkeypatch.setattr(settings, "heavy_requests_per_minute", 30)
    _buckets.clear()
    statuses = [client.get("/api/explore?q=x").status_code for _ in range(15)]
    _buckets.clear()
    assert statuses.count(429) >= 1
    limited = statuses.index(429)
    assert statuses[:limited] and all(s != 429 for s in statuses[:limited])


def test_no_secret_or_internal_detail_in_public_answers(client, hostile):
    from app.config import settings

    secret = settings.admin_token.get_secret_value()
    for path in (
        "/",
        "/api/version",
        "/health",
        "/api/stats/prepared?period=7",
        "/api/explore?view=tracks",
        "/api/stats/prepared?period=x",
        "/api/catalog/unknown",
        "/docs",
        "/openapi.json",
    ):
        text = client.get(path).text
        assert secret not in text, path
        assert "Traceback" not in text and "sqlalchemy" not in text.lower(), path
