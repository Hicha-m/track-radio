from time import monotonic

from fastapi import Request
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.services.search_text import register_search
from app.services.sqlite_runtime import prepare_temp_directory

prepare_temp_directory()

# Requests never share one small pool with long computations: interactive pages keep
# their own connections, while search, statistics and exports queue in a separate pool.
INTERACTIVE_POOL = {"pool_size": 8, "max_overflow": 4, "pool_timeout": 1}
HEAVY_POOL = {"pool_size": 2, "max_overflow": 1, "pool_timeout": 3}
DEFAULT_POOL = {"pool_size": 2, "max_overflow": 0, "pool_timeout": 5}


def make_engine(url: str, **pool):
    options = {**DEFAULT_POOL, **pool}
    if url.startswith("sqlite:"):
        options["connect_args"] = {"check_same_thread": False, "timeout": 5}
    result = create_engine(url, pool_pre_ping=True, **options)
    if result.dialect.name == "sqlite":
        event.listen(result, "connect", register_search)

        @event.listens_for(result, "connect")
        def configure_sqlite(connection, _):
            cursor = connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute(f"PRAGMA cache_size=-{settings.sqlite_cache_kib}")
            cursor.execute(f"PRAGMA mmap_size={settings.sqlite_mmap_bytes}")
            # Bound the WAL file left on disk after checkpoints.
            cursor.execute("PRAGMA journal_size_limit=67108864")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()

        @event.listens_for(result, "checkin")
        def clear_deadline(connection, record):
            if connection is not None and record.info.pop("request_deadline", False):
                connection.set_progress_handler(None, 0)

    return result


engine = make_engine(settings.database_url, **INTERACTIVE_POOL)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
_heavy = {}


def heavy_sessions():
    if "factory" not in _heavy:
        _heavy["factory"] = sessionmaker(
            bind=make_engine(settings.database_url, **HEAVY_POOL), expire_on_commit=False
        )
    return _heavy["factory"]


@event.listens_for(Session, "after_begin")
def apply_request_deadline(session, _transaction, connection):
    """Interrupt a request's SQL once its time budget is spent (SQLite only)."""
    if connection.dialect.name != "sqlite":
        return
    pooled = connection.connection
    raw, info = pooled.driver_connection, pooled.info
    deadline = session.info.get("deadline")
    if deadline is not None:
        raw.set_progress_handler(lambda: monotonic() > deadline, 10000)
        info["request_deadline"] = True
    elif info.pop("request_deadline", False):
        # Never clear a handler installed by someone else (profiling scripts).
        raw.set_progress_handler(None, 0)


def request_deadline(path: str, heavy: bool) -> float:
    if path.startswith("/api/export"):
        return settings.sql_export_seconds
    if path.startswith(("/api/admin", "/admin")):
        return settings.sql_admin_seconds
    return settings.sql_heavy_seconds if heavy else settings.sql_request_seconds


def get_db(request: Request):
    with SessionLocal() as session:
        session.info["deadline"] = monotonic() + request_deadline(request.url.path, False)
        yield session


def get_heavy_db(request: Request):
    with heavy_sessions()() as session:
        session.info["deadline"] = monotonic() + request_deadline(request.url.path, True)
        yield session


TEXT_FILTERS = ("q", "artist", "title", "raw", "genre")


def get_explore_db(request: Request):
    """Indexed lookups (a song, a station's latest plays) stay in the interactive pool."""
    params = request.query_params
    cheap = not any(params.get(name) for name in TEXT_FILTERS) and (
        bool(params.get("track_id"))
        or (params.get("view", "plays") == "plays" and params.get("sort", "newest") == "newest")
    )
    yield from (get_db if cheap else get_heavy_db)(request)
