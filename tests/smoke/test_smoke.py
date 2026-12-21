"""The smoke test itself, run against a real server process."""

import os
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import make_engine
from app.models import Play, Station
from app.services.prepared_rankings import refresh
from scripts import smoke

ROOT = Path(__file__).resolve().parents[2]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def server(database, revision="smoke-revision"):
    port = free_port()
    environment = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{database}",
        "APP_REVISION": revision,
        "PYTHONPATH": str(ROOT),
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--no-access-log"],
        cwd=ROOT,
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(150):
        try:
            urllib.request.urlopen(base + "/health", timeout=1)  # noqa: S310
            return process, base
        except OSError:
            time.sleep(0.1)
    process.kill()
    raise RuntimeError("server did not start")


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "radio.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{path}")
    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
    return path


@pytest.fixture
def running(database):
    process, base = server(database)
    yield base
    process.terminate()
    process.wait(10)


def collected(database):
    engine = make_engine(f"sqlite:///{database}")
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    now = datetime.now(UTC)
    with factory() as db:
        radio = Station(name="Radio", slug="radio", stream_url="https://example.test")
        db.add(radio)
        db.flush()
        db.add(
            Play(
                station_id=radio.id,
                artist="Artist",
                title="Song",
                detected_at=now - timedelta(minutes=1),
                last_seen_at=now,
                source="json",
                raw_metadata="song",
            )
        )
        db.commit()
    refresh(factory, now)
    engine.dispose()


def test_a_healthy_server_passes_every_check(database, running, capsys):
    collected(database)
    arguments = [running, "--revision", "smoke-revision", "--expect-data", "--max-seconds", "5"]
    assert smoke.main(arguments) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 10 and all('"status": 200' in line for line in lines)


def test_a_fresh_database_passes_only_while_preparing_is_allowed(running):
    assert smoke.main([running]) == 1
    assert smoke.main([running, "--allow-preparing"]) == 0


def test_a_wrong_revision_stale_views_or_no_collection_fail(database, running):
    collected(database)
    assert smoke.main([running, "--revision", "other"]) == 1
    assert smoke.main([running, "--stale-factor", "0"]) == 1
    engine = make_engine(f"sqlite:///{database}")
    with engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM plays")
    engine.dispose()
    assert smoke.main([running, "--expect-data"]) == 1


def test_an_unreachable_server_fails(capsys):
    assert smoke.main([f"http://127.0.0.1:{free_port()}", "--timeout", "2"]) == 1
    assert "failure" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        smoke.main(["file:///etc/passwd"])
