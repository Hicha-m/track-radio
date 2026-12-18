"""Visitor address and per-address rate limiting for costly public requests."""

import ipaddress
from collections import OrderedDict
from threading import Lock
from time import monotonic

from app.config import settings


def client_address(scope) -> str:
    """The visitor, not the tunnel: trust the configured proxy header only.

    The production API is reachable only through Cloudflare Tunnel, which sets
    CF-Connecting-IP; without CLIENT_IP_HEADER the TCP peer is used.
    """
    header = settings.client_ip_header.strip().lower().encode()
    if header:
        for name, value in scope.get("headers", []):
            if name == header:
                try:
                    return str(ipaddress.ip_address(value.decode("latin-1").strip()))
                except ValueError:
                    break
    client = scope.get("client")
    return client[0] if client else "unknown"


HEAVY_PREFIXES = ("/api/explore", "/api/export", "/api/playlists", "/api/stats/")
LIGHT_PATHS = {"/api/stats/prepared"}
_buckets = OrderedDict()
_lock = Lock()


def heavy(path: str) -> bool:
    return path.startswith(HEAVY_PREFIXES) and path not in LIGHT_PATHS


def take(address: str, now: float | None = None) -> float:
    """Consume one token; return 0 when allowed, otherwise seconds to wait."""
    per_minute = settings.heavy_requests_per_minute
    if per_minute <= 0:
        return 0.0
    now = monotonic() if now is None else now
    rate, burst = per_minute / 60, max(10, per_minute // 3)
    with _lock:
        tokens, updated = _buckets.pop(address, (burst, now))
        tokens = min(burst, tokens + (now - updated) * rate)
        if tokens < 1:
            _buckets[address] = (tokens, now)
            wait = (1 - tokens) / rate
        else:
            _buckets[address] = (tokens - 1, now)
            wait = 0.0
        while len(_buckets) > 4096:
            _buckets.popitem(last=False)
    return wait


class RateLimitMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and heavy(scope["path"]):
            wait = take(client_address(scope))
            if wait:
                body = "Trop de recherches rapprochées. Réessayez dans un instant.".encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 429,
                        "headers": [
                            (b"content-type", b"text/plain; charset=utf-8"),
                            (b"retry-after", str(max(1, round(wait))).encode()),
                            (b"cache-control", b"no-store"),
                        ],
                    }
                )
                return await send({"type": "http.response.body", "body": body})
        return await self.app(scope, receive, send)
