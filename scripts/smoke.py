"""Smoke test of a running Radio Tracker: it starts and its basic functions answer.

Standard library only: it runs after a deployment or from a monitor without the
application's dependencies. Prints one JSON line per check and exits 1 on failure.

    python scripts/smoke.py https://radio.hicham.dpdns.org --revision <sha> --max-seconds 10
"""

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime

PERIODS = ("1", "7", "30", "all")


class Failure(Exception):
    pass


def fetch(base, path, timeout):
    # The scheme is checked in main(): only http and https reach urlopen.
    request = urllib.request.Request(base + path, headers={"User-Agent": "radio-smoke/1"})  # noqa: S310
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            body, status, headers = response.read(), response.status, response.headers
    except urllib.error.HTTPError as error:
        body, status, headers = error.read(), error.code, error.headers
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise Failure(f"{path}: {type(error).__name__}") from None
    return status, headers, body, time.monotonic() - started


def checks(args):
    base = args.base_url.rstrip("/")

    def get(path, expected=(200,)):
        status, headers, body, elapsed = fetch(base, path, args.timeout)
        if status not in expected:
            raise Failure(f"{path}: HTTP {status}")
        if args.max_seconds and elapsed > args.max_seconds:
            raise Failure(f"{path}: {elapsed:.1f} s > {args.max_seconds} s")
        return status, headers, body, elapsed

    def health():
        return get("/health")

    def version():
        result = get("/api/version")
        revision = json.loads(result[2])["revision"]
        if args.revision and revision != args.revision:
            raise Failure(f"revision {revision} instead of {args.revision}")
        return result

    def home():
        result = get("/?days=7")
        page = result[2].decode()
        script = re.search(r'<script[^>]+src="(/assets/application\.js[^"]*)"', page)
        if 'id="chart-status"' not in page or not script:
            raise Failure("home page without its ranking or its script")
        get(script.group(1))
        return result

    def ranking(period):
        def check():
            accepted = (200, 503) if args.allow_preparing else (200,)
            result = get(f"/api/stats/prepared?period={period}&limit=5", accepted)
            if result[0] == 503:
                if not result[1].get("retry-after"):
                    raise Failure(f"ranking {period}: 503 without Retry-After")
                return result
            data = json.loads(result[2])
            age = (
                datetime.now(UTC) - datetime.fromisoformat(data["calculated_at"])
            ).total_seconds()
            if age > args.stale_factor * data["stale_after"]:
                raise Failure(f"ranking {period}: {age:.0f} s old")
            if args.expect_data and not data["items"]:
                raise Failure(f"ranking {period}: empty")
            return result

        check.__name__ = f"ranking_{period}"
        return check

    def now_playing():
        result = get("/api/stations/now-playing")
        items = json.loads(result[2])["items"]
        if args.expect_data and not any(i["status"] == "current" for i in items):
            raise Failure("no station currently collected")
        return result

    def blacklist_revision():
        return get("/api/exclusions/revision")

    def admin_session():
        result = get("/api/admin/session")
        if json.loads(result[2]).get("authenticated"):
            raise Failure("anonymous request seen as authenticated")
        return result

    return [
        health,
        version,
        home,
        *(ranking(p) for p in PERIODS),
        now_playing,
        blacklist_revision,
        admin_session,
    ]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url")
    parser.add_argument("--revision", help="Revision the server must report")
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--max-seconds", type=float, default=0, help="Slowest acceptable answer")
    parser.add_argument("--stale-factor", type=float, default=3, help="Of each view's cadence")
    parser.add_argument("--allow-preparing", action="store_true", help="Fresh database")
    parser.add_argument("--expect-data", action="store_true", help="Rankings and collection")
    parser.add_argument("--retries", type=int, default=0, help="Retries of a failing check")
    args = parser.parse_args(argv)
    if not args.base_url.startswith(("http://", "https://")):
        parser.error("base_url must be an http or https URL")
    failed = False
    for check in checks(args):
        for attempt in range(args.retries + 1):
            try:
                status, _headers, _body, elapsed = check()
                print(
                    json.dumps({"check": check.__name__, "status": status, "s": round(elapsed, 3)})
                )
                break
            except Failure as error:
                if attempt == args.retries:
                    print(json.dumps({"check": check.__name__, "failure": str(error)}))
                    failed = True
                else:
                    time.sleep(10)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
