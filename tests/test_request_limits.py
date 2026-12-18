"""Visitor address, rate limiting, SQL deadlines and saturation answers."""

import sqlite3
from time import monotonic
from typing import Annotated

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import client_address as limits
from app.config import settings

UNBOUNDED = "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) SELECT max(x) FROM n"
BOUNDED = (
    "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 300000) "
    "SELECT max(x) FROM n"
)


def scope(peer="172.18.0.5", header=None):
    headers = [(b"cf-connecting-ip", header.encode())] if header else []
    return {"client": (peer, 1234), "headers": headers}


def test_proxy_header_is_trusted_only_when_configured(monkeypatch):
    monkeypatch.setattr(settings, "client_ip_header", "")
    assert limits.client_address(scope(header="203.0.113.7")) == "172.18.0.5"
    monkeypatch.setattr(settings, "client_ip_header", "CF-Connecting-IP")
    assert limits.client_address(scope(header="203.0.113.7")) == "203.0.113.7"
    assert limits.client_address(scope(header="2001:db8::1")) == "2001:db8::1"
    # A malformed value never becomes an arbitrary throttling key.
    assert limits.client_address(scope(header="not-an-ip, 1.2.3.4")) == "172.18.0.5"


def test_admin_login_throttle_counts_each_visitor_behind_the_tunnel(client, monkeypatch):
    from app import admin_sessions

    monkeypatch.setattr(settings, "client_ip_header", "cf-connecting-ip")
    admin_sessions._attempts.clear()
    headers = {"Origin": "https://testserver", "X-Admin-Login": "1"}

    def login(address):
        return client.post(
            "/api/admin/login",
            json={"token": "wrong"},
            headers={**headers, "cf-connecting-ip": address},
        ).status_code

    assert [login("203.0.113.7") for _ in range(6)][-1] == 429
    # Another visitor, through the same tunnel peer, is not locked out.
    assert login("198.51.100.9") != 429
    admin_sessions._attempts.clear()


def test_heavy_routes_are_rate_limited_per_visitor(monkeypatch):
    monkeypatch.setattr(settings, "heavy_requests_per_minute", 30)
    limits._buckets.clear()
    now = monotonic()
    allowed = [limits.take("203.0.113.7", now) == 0 for _ in range(12)]
    assert allowed == [True] * 10 + [False] * 2
    assert limits.take("198.51.100.9", now) == 0
    assert limits.take("203.0.113.7", now + 2.5) == 0  # 30/min refills one token in 2 s
    assert limits.heavy("/api/explore") and limits.heavy("/api/stats/summary")
    assert not limits.heavy("/api/stats/prepared") and not limits.heavy("/api/stations")
    limits._buckets.clear()


def test_rate_limited_search_answers_429_with_retry_after(client, monkeypatch):
    monkeypatch.setattr(settings, "heavy_requests_per_minute", 30)
    limits._buckets.clear()
    statuses = [client.get("/api/explore").status_code for _ in range(11)]
    assert statuses[:10] == [200] * 10
    assert statuses[10] == 429
    response = client.get("/api/explore")
    assert int(response.headers["retry-after"]) >= 1
    assert client.get("/api/stats/prepared").status_code != 429
    limits._buckets.clear()


def test_request_deadline_interrupts_sql_and_answers_503(tmp_path, monkeypatch):
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient

    from app import database
    from app.main import database_interrupted

    engine = database.make_engine(f"sqlite:///{tmp_path / 'slow.db'}", pool_size=1)
    factory = database.sessionmaker(bind=engine)

    def session(request: database.Request):
        with factory() as db:
            db.info["deadline"] = monotonic() + database.request_deadline(request.url.path, False)
            yield db

    app = FastAPI()
    app.add_exception_handler(OperationalError, database_interrupted)

    @app.get("/slow")
    def slow(db: Annotated[Session, Depends(session)]):
        # An unbounded recursive query; only the deadline can stop it.
        return db.execute(text(UNBOUNDED)).scalar()

    monkeypatch.setattr(settings, "sql_request_seconds", 0.2)
    started = monotonic()
    response = TestClient(app).get("/slow")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert monotonic() - started < 3
    # The pooled connection is reusable and no longer carries the request deadline.
    with factory() as db:
        assert db.execute(text("SELECT 1")).scalar() == 1
        raw = db.connection().connection.driver_connection
        assert isinstance(raw, sqlite3.Connection)
    engine.dispose()


def test_worker_sessions_have_no_deadline(tmp_path):
    from app import database

    engine = database.make_engine(f"sqlite:///{tmp_path / 'worker.db'}")
    with database.sessionmaker(bind=engine)() as db:
        assert "deadline" not in db.info
        assert db.execute(text(BOUNDED)).scalar() == 300000
    engine.dispose()


def test_pool_saturation_answers_503_quickly(client, monkeypatch):
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    from app.main import app

    @app.get("/__saturated")
    def saturated():
        raise PoolTimeout("QueuePool limit reached")

    try:
        response = client.get("/__saturated")
        assert response.status_code == 503
        assert response.headers["retry-after"] == "2"
    finally:
        app.router.routes = [
            r for r in app.router.routes if getattr(r, "path", "") != "/__saturated"
        ]


@pytest.mark.parametrize(
    ("path", "heavy", "expected"),
    [
        ("/api/stations/now-playing", False, "sql_request_seconds"),
        ("/api/explore", True, "sql_heavy_seconds"),
        ("/api/admin/dashboard", False, "sql_admin_seconds"),
        ("/api/export", True, "sql_export_seconds"),
    ],
)
def test_deadline_budget_per_route(path, heavy, expected):
    from app.database import request_deadline

    assert request_deadline(path, heavy) == getattr(settings, expected)


@pytest.mark.parametrize(
    ("query", "heavy"),
    [
        ("view=tracks&track_id=" + "a" * 64, False),
        ("view=plays&station_id=3&sort=newest&page=2", False),
        ("", False),
        ("view=tracks", True),
        ("view=plays&sort=artist", True),
        ("q=daft", True),
        ("track_id=" + "a" * 64 + "&q=live", True),
        ("genre=Pop", True),
    ],
)
def test_explore_pool_choice(query, heavy, monkeypatch):
    from starlette.requests import Request

    from app import database

    chosen = []
    monkeypatch.setattr(database, "get_db", lambda request: iter([chosen.append("light")]))
    monkeypatch.setattr(database, "get_heavy_db", lambda request: iter([chosen.append("heavy")]))
    request = Request(
        {"type": "http", "path": "/api/explore", "query_string": query.encode(), "headers": []}
    )
    list(database.get_explore_db(request))
    assert chosen == ["heavy" if heavy else "light"]
