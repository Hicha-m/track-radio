from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def stack(migrated, monkeypatch):
    """The API, the collector and the preparer on one migrated file database."""
    from app import main, worker
    from app.database import get_db, get_explore_db, get_heavy_db
    from app.services import prepared_rankings, stats

    def request_session():
        with migrated() as session:
            yield session

    for dependency in (get_db, get_explore_db, get_heavy_db):
        main.app.dependency_overrides[dependency] = request_session
    monkeypatch.setattr(worker, "SessionLocal", migrated)
    main._served.clear()
    prepared_rankings._results.clear()
    stats._cache.clear()
    with TestClient(main.app, base_url="https://testserver") as client:
        yield {"client": client, "factory": migrated}
    main.app.dependency_overrides.clear()


@contextmanager
def admin(client):
    from app.admin_sessions import _attempts

    _attempts.clear()
    login = client.post(
        "/api/admin/login",
        json={"token": "test-admin-token"},
        headers={"Origin": "https://testserver", "X-Admin-Login": "1"},
    )
    assert login.status_code == 200
    yield {"Origin": "https://testserver", "X-CSRF-Token": login.json()["csrf_token"]}
    client.post("/api/admin/logout", json={}, headers={"Origin": "https://testserver"})
