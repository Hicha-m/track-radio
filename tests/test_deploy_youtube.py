"""Execute the actual deployment smoke-check with isolated service/database dependencies."""

from pathlib import Path

import pytest
from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.models import ServiceQuota
from app.services import youtube


def deployment_check():
    script = Path("scripts/deploy.sh").read_text()
    youtube = script.split('"$release/youtube.key" ]]; then', 2)[2]
    return youtube.split("compose exec -T api python - <<'PY'", 1)[1].split("\nPY\n", 1)[0]


def test_deployment_smoke_uses_persistent_database(db, monkeypatch):
    monkeypatch.setattr("app.database.SessionLocal", sessionmaker(bind=db.get_bind()))
    monkeypatch.setattr(settings, "youtube_api_key", SecretStr("test-only"))

    async def search(*args):
        return {
            "status": "matched",
            "candidates": [{"id": "abcdefghijk", "title": "Fixture", "channel": "Fixture"}],
        }

    monkeypatch.setattr(youtube, "search_remote", search)
    exec(compile(deployment_check(), "deploy-youtube-check", "exec"), {})
    assert db.get(ServiceQuota, "youtube").used == 1


def test_exhausted_quota_does_not_fail_an_otherwise_healthy_deployment(monkeypatch):
    async def exhausted(*args):
        raise HTTPException(429, "Quota atteint.")

    monkeypatch.setattr(youtube, "discover", exhausted)
    exec(compile(deployment_check(), "deploy-youtube-check", "exec"), {})


def test_real_youtube_failure_remains_visible_to_deployment(monkeypatch):
    async def failed(*args):
        raise HTTPException(503, "Service indisponible.")

    monkeypatch.setattr(youtube, "discover", failed)
    with pytest.raises(SystemExit) as error:
        exec(compile(deployment_check(), "deploy-youtube-check", "exec"), {})
    assert error.value.code == 1


@pytest.mark.parametrize("locked,passes", [(2, True), (99, False)])
def test_a_busy_database_after_the_restart_is_waited_for_but_not_forever(
    monkeypatch, locked, passes
):
    calls = []

    async def busy(*args):
        calls.append(1)
        if len(calls) <= locked:
            raise OperationalError("UPDATE", {}, Exception("database is locked"))
        return {"status": "matched", "candidates": [{"id": "abcdefghijk"}]}

    monkeypatch.setattr(youtube, "discover", busy)
    monkeypatch.setattr("time.sleep", lambda _: None)
    check = compile(deployment_check(), "deploy-youtube-check", "exec")
    if passes:
        exec(check, {})
        assert len(calls) == 3
    else:
        with pytest.raises(SystemExit):
            exec(check, {})
        assert len(calls) == 6
