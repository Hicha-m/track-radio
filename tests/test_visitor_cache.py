"""Answers shared between visitors: one computation, never someone else's data."""

import asyncio

import pytest

from app import visitor_cache
from app.config import settings
from app.models import Station
from app.visitor_cache import VisitorCacheMiddleware, cache


@pytest.fixture(autouse=True)
def sharing(monkeypatch):
    monkeypatch.setattr(settings, "visitor_cache_seconds", 60)
    cache.clear()
    yield
    cache.clear()


def scope(path="/", method="GET", query=b"", **headers):
    names = [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]
    return {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query,
        "headers": names,
    }


class Application:
    """Counts its calls; answers once `gate` is open."""

    def __init__(self, status=200, headers=(), body=b"answer"):
        self.calls, self.gate = 0, asyncio.Event()
        self.status, self.headers, self.body = status, list(headers), body
        self.gate.set()

    async def __call__(self, scope, receive, send):
        self.calls += 1
        number = self.calls
        await self.gate.wait()
        await send({"type": "http.response.start", "status": self.status, "headers": self.headers})
        await send({"type": "http.response.body", "body": self.body + str(number).encode()})


async def ask(app, request):
    messages = []

    async def send(message):
        messages.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    await app(request, receive, send)
    return messages[0]["status"], messages[1]["body"]


def test_a_crowd_asking_together_costs_one_computation():
    async def run():
        inner = Application()
        app = VisitorCacheMiddleware(inner)
        inner.gate.clear()
        crowd = [asyncio.create_task(ask(app, scope())) for _ in range(100)]
        await asyncio.sleep(0)
        inner.gate.set()
        assert set(await asyncio.gather(*crowd)) == {(200, b"answer1")}
        assert await ask(app, scope()) == (200, b"answer1")
        assert inner.calls == 1

    asyncio.run(run())


def test_a_visitor_leaving_does_not_interrupt_the_others():
    async def run():
        inner = Application()
        app = VisitorCacheMiddleware(inner)
        inner.gate.clear()
        first = asyncio.create_task(ask(app, scope()))
        await asyncio.sleep(0)
        second = asyncio.create_task(ask(app, scope()))
        await asyncio.sleep(0)
        first.cancel()
        inner.gate.set()
        assert await second == (200, b"answer1")

    asyncio.run(run())


@pytest.mark.parametrize(
    "request_scope",
    [
        scope(authorization="Bearer x"),
        scope(cookie="a=b; __Host-radio_admin=secret"),
        scope("/admin/dashboard"),
        scope("/api/admin/dashboard"),
        scope("/api/export"),
        scope("/api/stations/1/artwork/other"),
        scope(method="HEAD"),
    ],
)
def test_personal_or_unlisted_requests_are_never_shared(request_scope):
    async def run():
        inner = Application()
        app = VisitorCacheMiddleware(inner)
        await ask(app, scope(request_scope["path"]))
        before = inner.calls
        await ask(app, request_scope)
        await ask(app, request_scope)
        assert inner.calls == before + 2

    asyncio.run(run())


def test_language_and_query_have_their_own_answer():
    async def run():
        inner = Application()
        app = VisitorCacheMiddleware(inner)
        requests = [
            scope(),
            scope(cookie="radio_language=en"),
            scope(query=b"days=30"),
        ]
        bodies = {(await ask(app, request))[1] for request in requests * 2}
        assert len(bodies) == inner.calls == 3
        # An unknown language is served in French: it creates no entry of its own.
        assert (await ask(app, scope(cookie="radio_language=xx")))[1] == b"answer1"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("status", "headers"), [(503, []), (500, []), (422, []), (200, [(b"Set-Cookie", b"a=b")])]
)
def test_failures_and_cookies_are_not_kept(status, headers):
    async def run():
        inner = Application(status, headers)
        app = VisitorCacheMiddleware(inner)
        assert (await ask(app, scope()))[0] == status
        await ask(app, scope())
        assert inner.calls == 2 and not cache.answers and not cache.pending

    asyncio.run(run())


def test_an_error_reaches_every_waiting_visitor_then_is_forgotten():
    async def broken(scope, receive, send):
        await asyncio.sleep(0)
        raise RuntimeError("broken")

    async def run():
        app = VisitorCacheMiddleware(broken)
        results = await asyncio.gather(
            *(ask(app, scope()) for _ in range(3)), return_exceptions=True
        )
        assert [type(r) for r in results] == [RuntimeError] * 3
        assert not cache.pending

    asyncio.run(run())


def test_a_write_discards_answers_computed_before_it():
    async def run():
        inner = Application()
        app = VisitorCacheMiddleware(inner)
        inner.gate.clear()
        early = asyncio.create_task(ask(app, scope()))
        await asyncio.sleep(0.01)
        cache.clear()  # What a write does while the answer is being computed.
        late = asyncio.create_task(ask(app, scope()))
        await asyncio.sleep(0.01)
        inner.gate.set()
        assert (await early)[1] == b"answer1"
        assert (await late)[1] == b"answer2"
        assert (await ask(app, scope()))[1] == b"answer2"

        refused = VisitorCacheMiddleware(Application(status=403))
        await ask(refused, scope("/api/admin/exclusions", "POST"))
        assert cache.answers
        accepted = VisitorCacheMiddleware(Application(status=200))
        await ask(accepted, scope("/api/admin/exclusions", "POST"))
        assert not cache.answers and cache.size == 0

    asyncio.run(run())


def test_memory_is_bounded(monkeypatch):
    monkeypatch.setattr(visitor_cache, "MAX_BYTES", 10 * (visitor_cache.ENTRY_OVERHEAD + 1100))

    async def run():
        app = VisitorCacheMiddleware(Application(body=b"x" * 1000))
        for number in range(50):
            await ask(app, scope(query=b"q=%d" % number))
        assert 5 <= len(cache.answers) <= 10
        assert cache.size == sum(cache._weight(k, a) for k, (_, a) in cache.answers.items())
        cache.clear()
        monkeypatch.setattr(visitor_cache, "MAX_BODY", 10)
        await ask(app, scope())
        assert not cache.answers

    asyncio.run(run())


def test_answers_expire(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(visitor_cache, "monotonic", lambda: now[0])

    async def run():
        inner = Application()
        app = VisitorCacheMiddleware(inner)
        await ask(app, scope("/api/stats/prepared"))
        now[0] += visitor_cache.KEEP["/api/stats/prepared"] - 0.1
        await ask(app, scope("/api/stats/prepared"))
        assert inner.calls == 1
        now[0] += 0.2
        await ask(app, scope("/api/stats/prepared"))
        assert inner.calls == 2

    asyncio.run(run())


def test_shared_answers_keep_the_security_headers_and_the_blacklist_applies_at_once(client, db):
    db.add(Station(name="A", slug="a", stream_url="https://example.test/a"))
    db.commit()
    first, second = client.get("/"), client.get("/")
    assert cache.answers
    assert first.text == second.text
    assert first.headers == second.headers
    assert "frame-ancestors 'none'" in second.headers["content-security-policy"]
    before = client.get("/api/exclusions/revision").json()["revision"]
    response = client.post(
        "/api/admin/exclusions",
        json={"artist": "Artist", "title": "Hidden"},
        headers={"Authorization": "Bearer test-admin-token"},
    )
    assert response.status_code < 300
    assert client.get("/api/exclusions/revision").json()["revision"] != before


def test_personal_ranking_equals_the_one_computed_in_sql(db):
    """Hiding titles in the common ranking gives exactly the rows of the SQL filter."""
    import json
    import random
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.orm import sessionmaker

    from app.models import Play
    from app.services import prepared_rankings as rankings
    from app.services.exclusions import canonical_exclusions, global_revision

    rng = random.Random(5)
    names = ["L'Été", "L’Été", "l'ete", "Beyoncé  Live", "Beyonce Live", "Été", None, ""]
    stations = [Station(name=n, slug=n, stream_url=f"https://example.test/{n}") for n in "abc"]
    db.add_all(stations)
    db.flush()
    now = datetime.now(UTC)
    for _ in range(900):
        artist = rng.choice(names)
        title = rng.choice([rng.choice(names[:6]), f"Titre {rng.randint(1, 200)}"])
        at = now - timedelta(minutes=rng.randint(1, 1000))
        station = rng.choice(stations).id
        db.add(
            Play(
                station_id=station,
                artist=artist,
                title=title,
                raw_metadata="x",
                detected_at=at,
                last_seen_at=at,
                source="icy",
            )
        )
    db.commit()
    rankings.refresh(sessionmaker(bind=db.get_bind(), expire_on_commit=False))
    ids, shared = [s.id for s in stations], 0
    for _ in range(150):
        tracks = [
            {"artist": rng.choice(names), "title": rng.choice([*names[:6], "Titre 3", "Titre 40"])}
            for _ in range(rng.randint(1, 12))
        ]
        exclusions = canonical_exclusions(json.dumps(tracks))
        limit = rng.choice([1, 20, 100])
        scope = rng.choice([(None, ()), (ids[0], ()), (None, tuple(ids[:2]))])
        state = rankings._state_key(db, "7", global_revision(db))
        fast = rankings._personal(db, "7", limit, exclusions, *scope, state)
        rows = rankings._ranked(db, "7", limit, exclusions, *scope, False)
        if fast is not None:
            shared += 1
            assert fast == tuple((r.artist, r.title, r.plays) for r in rows if r.plays)
    assert shared > 15


def test_current_titles_are_common_unless_the_visitor_hides_one(client, db):
    from datetime import UTC, datetime, timedelta

    from app.models import Play
    from app.services import station_now_playing as service

    station = Station(name="A", slug="a", stream_url="https://example.test/a")
    db.add(station)
    db.flush()
    for minutes, title in ((10, "Before"), (1, "Now")):
        at = datetime.now(UTC) - timedelta(minutes=minutes)
        db.add(
            Play(
                station_id=station.id,
                artist="Artist",
                title=title,
                raw_metadata="x",
                detected_at=at,
                last_seen_at=at,
                source="icy",
            )
        )
    db.commit()

    def shown(*titles):
        hidden = "[" + ",".join(f'{{"artist":"Artist","title":"{t}"}}' for t in titles) + "]"
        params = {"exclusions": hidden} if titles else {}
        return client.get("/api/stations/now-playing", params=params).json()["items"][0]

    service._shared.clear()
    assert shown()["track"]["title"] == "Now"
    assert shown("Other") == shown()
    assert shown("Now")["track"]["title"] == "Before"
    assert shown("Now", "Before")["track"] is None


def test_a_title_cannot_close_the_script_embedding_the_ranking():
    import json

    from app.main import chart_script

    title = "</script><script>alert('1' && 2)</script>"
    script = chart_script({"title": title}).decode()
    inside = script.removeprefix('<script id="chart-initial" type="application/json">')
    inside = inside.removesuffix("</script>")
    assert not set("<>&'") & set(inside)
    assert json.loads(inside) == {"title": title}
