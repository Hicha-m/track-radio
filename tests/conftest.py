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
# Most tests write to the database directly between two requests; the answers shared
# between visitors have their own tests.
os.environ["VISITOR_CACHE_SECONDS"] = "0"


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
    from app import artwork_api, main
    from app.database import get_db, get_explore_db, get_heavy_db
    from app.discover_api import _cache as discover_cache
    from app.main import app
    from app.services import prepared_rankings
    from app.services.explorer import _cache as explorer_cache
    from app.services.stats import _cache

    _cache.clear()
    explorer_cache.clear()
    discover_cache.clear()
    # Per-process caches would otherwise carry one test's rankings into the next.
    main._served.clear()
    prepared_rankings._results.clear()
    artwork_api._answers.clear()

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


LAYERS = {
    "integration",
    "budget",
    "contract",
    "fuzz",
    "security",
    "integrity",
    "smoke",
    "acceptance",
    "e2e",
}


def pytest_collection_modifyitems(config, items):
    """Each folder is a layer of the test pyramid; tests at the root are unit tests."""
    root = config.rootpath / "tests"
    for item in items:
        parts = item.path.relative_to(root).parts
        layer = parts[0] if len(parts) > 1 and parts[0] in LAYERS else "unit"
        item.add_marker(getattr(pytest.mark, layer))


@pytest.fixture
def migrated(tmp_path, monkeypatch):
    """A file database built by the real migrations, with its sessions.

    Unlike `db` (create_all in memory), it has the production schema, triggers,
    WAL and pools: what integration tests need."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy.orm import sessionmaker

    from app.config import settings
    from app.database import make_engine

    url = f"sqlite:///{tmp_path / 'radio.db'}"
    monkeypatch.setattr(settings, "database_url", url)
    command.upgrade(Config("alembic.ini"), "head")
    engine = make_engine(url, pool_size=4, max_overflow=2)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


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
