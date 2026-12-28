"""One computation for all the visitors who ask for the same thing at the same moment.

A home page is some fourteen requests, identical for every visitor. Each took a thread,
a connection and a rendering: a few dozen visitors filled the small server. Here the
first request computes the answer, those arriving meanwhile wait for it, and it then
serves everyone for a few seconds, from the event loop alone.

Only anonymous answers are shared: a request carrying an administrator session or an
Authorization header always goes through. Any successful write in this process (blacklist,
catalogue, stations) empties the cache before its answer is sent, so a hidden title
disappears at once; the collector's writes show after KEEP seconds at most."""

import asyncio
import re
from collections import OrderedDict
from http.cookies import CookieError, SimpleCookie
from threading import Lock
from time import monotonic

from app.admin_sessions import COOKIE
from app.config import settings

# Seconds an answer is kept, by path; every other path is computed for each request.
KEEP = {
    "/": 5,
    "/classement": 5,
    "/ma-musique": 5,
    "/comparer": 5,
    "/radio": 5,
    "/radios": 5,
    "/stats": 5,
    "/recherche": 5,
    "/api/stats/prepared": 2,
    "/api/stations/now-playing": 2,
    "/api/exclusions/revision": 2,
    "/api/explore": 5,
    "/api/discover/home": 5,
    "/api/discover/movement": 5,
    "/api/discover/track": 5,
    "/api/discover/station": 5,
    "/api/discover/compare": 5,
    # Without a session cookie the answer is always « not authenticated ».
    "/api/admin/session": 60,
}
ARTWORK = re.compile(r"/api/stations/\d{1,19}/artwork")
ARTWORK_KEEP = 60
SHARED_STATUS = {200, 302, 307, 404}
MAX_BYTES = 8 * 1024 * 1024
MAX_BODY = 1024 * 1024
ENTRY_OVERHEAD = 1024
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def keep_seconds(path):
    keep = KEEP.get(path)
    if keep is None and ARTWORK.fullmatch(path):
        keep = ARTWORK_KEEP
    return min(keep or 0, settings.visitor_cache_seconds)


def shared_key(scope):
    """What the answer depends on, or None when it belongs to one visitor."""
    language = ""
    for name, value in scope.get("headers", []):
        if name == b"authorization":
            return None
        if name == b"cookie":
            text = value.decode("latin-1")
            if COOKIE in text:
                return None
            if "radio_language" in text:
                try:
                    found = SimpleCookie(text).get("radio_language")
                except CookieError:
                    return None
                # Only known languages: the cookie must not multiply the entries.
                language = found.value if found and found.value in ("fr", "en") else ""
    return scope["path"], scope.get("query_string", b""), language


class VisitorCache:
    """Used from the event loop only: no lock."""

    def __init__(self):
        self.answers, self.pending, self.size = OrderedDict(), {}, 0

    def clear(self):
        # Answers being computed may predate the write: nobody else joins or keeps them.
        self.answers.clear()
        self.pending.clear()
        self.size = 0

    def get(self, key):
        entry = self.answers.get(key)
        if entry is None:
            return None
        if entry[0] <= monotonic():
            self._drop(key)
            return None
        self.answers.move_to_end(key)
        return entry[1]

    def _drop(self, key):
        self.size -= self._weight(key, self.answers.pop(key)[1])

    @staticmethod
    def _weight(key, answer):
        return len(answer[2]) + len(key[1]) + ENTRY_OVERHEAD

    def put(self, key, answer, seconds):
        if answer[0] not in SHARED_STATUS or len(answer[2]) > MAX_BODY:
            return
        if any(name.lower() == b"set-cookie" for name, _ in answer[1]):
            return
        if key in self.answers:
            self._drop(key)
        self.answers[key] = (monotonic() + seconds, answer)
        self.size += self._weight(key, answer)
        while self.size > MAX_BYTES:
            self._drop(next(iter(self.answers)))


class SharedValues:
    """Parts common to answers that differ: read by request threads, a few seconds old.

    Emptied with the shared answers. A thread that read the database just before a write
    may store its value just after: it then lives `seconds` at most."""

    instances = []

    def __init__(self, seconds, kept):
        self.seconds, self.kept, self.values, self.lock = seconds, kept, OrderedDict(), Lock()
        self.instances.append(self)

    def get(self, key):
        with self.lock:
            entry = self.values.get(key)
            return entry[1] if entry and entry[0] > monotonic() else None

    def put(self, key, value):
        seconds = min(self.seconds, settings.visitor_cache_seconds)
        if seconds <= 0:
            return
        with self.lock:
            self.values.pop(key, None)
            self.values[key] = (monotonic() + seconds, value)
            while len(self.values) > self.kept:
                self.values.popitem(last=False)

    def clear(self):
        with self.lock:
            self.values.clear()


def clear_shared():
    cache.clear()
    for values in SharedValues.instances:
        values.clear()


cache = VisitorCache()


async def compute(app, scope):
    """(status, headers, body) of the application's answer."""
    status, headers, body = 500, [], bytearray()
    asked = False

    async def receive():
        nonlocal asked
        if asked:
            # The answer is for several visitors: one leaving does not interrupt it.
            await asyncio.Event().wait()
        asked = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        nonlocal status, headers
        if message["type"] == "http.response.start":
            status, headers = message["status"], list(message.get("headers", []))
        elif message["type"] == "http.response.body":
            body.extend(message.get("body", b""))

    await app(dict(scope), receive, send)
    return status, headers, bytes(body)


class VisitorCacheMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["method"] not in SAFE_METHODS:
            return await self._write(scope, receive, send)
        seconds = keep_seconds(scope["path"]) if scope["method"] == "GET" else 0
        key = shared_key(scope) if seconds > 0 else None
        if key is None:
            return await self.app(scope, receive, send)
        answer = cache.get(key)
        if answer is None:
            task = cache.pending.get(key)
            if task is None:
                task = asyncio.create_task(self._fill(key, scope, seconds))
                cache.pending[key] = task
            answer = await asyncio.shield(task)
        status, headers, body = answer
        await send({"type": "http.response.start", "status": status, "headers": list(headers)})
        await send({"type": "http.response.body", "body": body})

    async def _fill(self, key, scope, seconds):
        task = asyncio.current_task()
        try:
            answer = await compute(self.app, scope)
            if cache.pending.get(key) is task:
                cache.put(key, answer, seconds)
            return answer
        finally:
            if cache.pending.get(key) is task:
                del cache.pending[key]

    async def _write(self, scope, receive, send):
        async def clearing_send(message):
            if message["type"] == "http.response.start" and message["status"] < 400:
                clear_shared()
            await send(message)

        await self.app(scope, receive, clearing_send)
