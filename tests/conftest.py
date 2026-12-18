import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import Base
from app.services.search_text import register_search

os.environ["DATABASE_URL"] = "sqlite:///./test-unused.db"
os.environ["ADMIN_TOKEN"] = "test-admin-token"
# Most tests issue many searches quickly; the limiter has its own tests.
os.environ["HEAVY_REQUESTS_PER_MINUTE"] = "0"


@pytest.fixture(autouse=True)
def no_live_spotify_credentials(monkeypatch):
    from pydantic import SecretStr

    from app.config import settings

    monkeypatch.setattr(settings, "spotify_client_id", SecretStr(""))
    monkeypatch.setattr(settings, "spotify_client_secret", SecretStr(""))


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    event.listen(engine, "connect", register_search)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, expire_on_commit=False)() as session:
        yield session
    engine.dispose()


@pytest.fixture
def client(db):
    from app.database import get_db, get_explore_db, get_heavy_db
    from app.main import app
    from app.services.explorer import _cache as explorer_cache
    from app.services.stats import _cache

    _cache.clear()
    explorer_cache.clear()

    def request_session():
        try:
            yield db
        finally:
            db.rollback()

    app.dependency_overrides[get_db] = request_session
    app.dependency_overrides[get_heavy_db] = request_session
    app.dependency_overrides[get_explore_db] = request_session
    with TestClient(app) as result:
        yield result
    app.dependency_overrides.clear()
