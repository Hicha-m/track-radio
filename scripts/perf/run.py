"""Measure server latency on a synthetic database, as a browser loads the pages.

A fresh API process is started with the production uvicorn options. The first
home page load is measured alone ("cold"), then visitors reload the home page while
searchers use /recherche and the ranking preparer runs in the background.
Percentiles are computed per route; a threshold failure exits with status 1.
"""

import argparse
import asyncio
import json
import os
import random
import shlex
import signal
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

import httpx

ROOT = Path(__file__).resolve().parents[2]
# Loading the certificates for each visitor took more CPU than the requests measured.
TLS = ssl.create_default_context()
UVICORN = "--workers 1 --timeout-keep-alive 5 --no-access-log"
HOME_API = [
    "/api/stats/prepared?limit=20&period=7",
    "/api/exclusions/revision",
    "/api/stations/now-playing?",
    "/api/admin/session",
]
SEARCH_DEFAULT = (
    "/api/explore?artist_status=any&min_plays=1&page=1&page_size=50&sort=newest&view=tracks"
)
PREPARE_ONCE = """
from app.database import SessionLocal
from app.services.prepared_rankings import refresh
refresh(SessionLocal)
"""
# The production loop itself, with its per-period cadence.
PREPARER = """
import asyncio
from app.database import SessionLocal
from app.services.prepared_rankings import loop
asyncio.run(loop(SessionLocal))
"""


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def route_name(path):
    name = path.split("?")[0]
    if name.endswith("/artwork"):
        return "/api/stations/N/artwork"
    if name == "/api/explore":
        return "/api/explore (texte)" if "q=" in path else "/api/explore (défaut)"
    return name


class Recorder:
    def __init__(self):
        self.samples, self.errors = {}, {}

    async def get(self, client, base, path, accepted=(200, 307, 404), body=None):
        started = time.perf_counter()
        try:
            response = await client.get(base + path, timeout=90)
            status = response.status_code
            if body is not None:
                body["body"] = response.content
        except httpx.HTTPError as error:
            status = type(error).__name__
        elapsed = (time.perf_counter() - started) * 1000
        name = route_name(path)
        self.samples.setdefault(name, []).append(elapsed)
        if status not in accepted:
            key = f"{name} {status}"
            self.errors[key] = self.errors.get(key, 0) + 1
        return elapsed

    def summary(self):
        def quantile(values, q):
            ordered = sorted(values)
            return ordered[min(len(ordered) - 1, int(len(ordered) * q))]

        return {
            name: {
                "n": len(values),
                "p50": round(quantile(values, 0.5), 1),
                "p95": round(quantile(values, 0.95), 1),
                "max": round(max(values), 1),
            }
            for name, values in sorted(self.samples.items())
        }


async def home(recorder, client, base, stations, artwork, page="/", api=HOME_API):
    started = time.perf_counter()
    await recorder.get(client, base, page)
    paths = api + ([f"/api/stations/{s}/artwork" for s in stations] if artwork else [])
    await asyncio.gather(*(recorder.get(client, base, path) for path in paths))
    recorder.samples.setdefault("PAGE ACCUEIL COMPLÈTE", []).append(
        (time.perf_counter() - started) * 1000
    )


def varied_home(stations, rng):
    """A home page of the visitor's own: period, stations and hidden titles.

    Identical pages share one computation on the server; these mostly do not."""
    period = rng.choice(["1", "7", "7", "30", "all"])
    chosen = rng.sample(stations, rng.choice([0, 0, 1, 2, 3]))
    selection = f"&station_ids={','.join(map(str, chosen))}" if chosen else ""
    hidden = ""
    if rng.random() < 0.3:
        titles = [{"title": f"Titre {rng.randint(1, 4000)}", "artist": None} for _ in range(3)]
        hidden = "&exclusions=" + quote(json.dumps(titles))
    return f"/?days={period}{selection}", [
        f"/api/stats/prepared?limit=20&period={period}{selection}{hidden}",
        "/api/exclusions/revision",
        f"/api/stations/now-playing?{hidden[1:]}",
        "/api/admin/session",
    ]


async def visitor(recorder, base, stations, artwork, deadline, rng, varied=False):
    while time.monotonic() < deadline:
        # A new visitor: no shared connection.
        async with httpx.AsyncClient(verify=TLS) as client:
            page = varied_home(stations, rng) if varied else ("/", HOME_API)
            await home(recorder, client, base, stations, artwork, *page)
        await asyncio.sleep(rng.uniform(1, 4))


async def searcher(recorder, base, deadline, rng):
    async with httpx.AsyncClient() as client:
        while time.monotonic() < deadline:
            await recorder.get(client, base, "/recherche")
            await recorder.get(client, base, SEARCH_DEFAULT)
            term = f"titre {rng.randint(1, 4000)}"
            await recorder.get(client, base, f"/api/explore?view=tracks&q={term}")
            await asyncio.sleep(rng.uniform(3, 8))


def wait_ready(base, process):
    for _ in range(300):
        if process.poll() is not None:
            raise RuntimeError("Le serveur s'est arrêté au démarrage.")
        try:
            if httpx.get(base + "/health", timeout=2).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise RuntimeError("Le serveur ne répond pas.")


async def campaign(args, base, stations):
    rng = random.Random(args.seed)
    cold = Recorder()
    async with httpx.AsyncClient() as client:
        await home(cold, client, base, stations, args.artwork)
    load = Recorder()
    deadline = time.monotonic() + args.seconds
    await asyncio.gather(
        *(visitor(load, base, stations, args.artwork, deadline, rng) for _ in range(args.visitors)),
        *(searcher(load, base, deadline, rng) for _ in range(args.searchers)),
    )
    return cold, load


def stations_of(database):
    import sqlite3

    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            "SELECT id FROM stations WHERE slug NOT LIKE 'skyrock-%' ORDER BY name"
        )
        return [row[0] for row in rows][:9]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--seconds", type=float, default=60)
    parser.add_argument("--visitors", type=int, default=10)
    parser.add_argument("--searchers", type=int, default=2)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--no-artwork", dest="artwork", action="store_false")
    parser.add_argument("--no-preparer", dest="preparer", action="store_false")
    parser.add_argument("--uvicorn", default=None, help="Options uvicorn (défaut : Dockerfile)")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--max-home-p95", type=float, help="Seuil p95 de chaque API d'accueil")
    parser.add_argument("--max-page-p95", type=float, help="Seuil p95 de la page complète")
    parser.add_argument("--max-errors", type=int, default=None)
    args = parser.parse_args()

    database = args.database.resolve()
    environment = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{database}",
        "ADMIN_TOKEN": "",
        "PYTHONPATH": str(ROOT),
    }
    options = args.uvicorn or dockerfile_options()
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    subprocess.run(
        [sys.executable, "-c", PREPARE_ONCE],
        cwd=ROOT,
        env=environment,
        check=True,
    )
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1"]
        + ["--port", str(port), *shlex.split(options)],
        cwd=ROOT,
        env=environment,
    )
    preparer = None
    try:
        wait_ready(base, server)
        if args.preparer:
            preparer = subprocess.Popen([sys.executable, "-c", PREPARER], cwd=ROOT, env=environment)
        cold, load = asyncio.run(campaign(args, base, stations_of(database)))
    finally:
        for process in (preparer, server):
            if process and process.poll() is None:
                process.send_signal(signal.SIGTERM)
                process.wait(timeout=20)

    report = {
        "uvicorn": options,
        "visitors": args.visitors,
        "searchers": args.searchers,
        "seconds": args.seconds,
        "preparer": args.preparer,
        "cold": cold.summary(),
        "cold_errors": cold.errors,
        "load": load.summary(),
        "load_errors": load.errors,
    }
    print_report(report)
    if args.output:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    sys.exit(0 if passes(report, args) else 1)


def dockerfile_options():
    command = (ROOT / "Dockerfile").read_text().split("exec uvicorn app.main:app", 1)[1]
    options = shlex.split(command.split('"]', 1)[0])
    skip = {"--host", "--port"}
    kept, index = [], 0
    while index < len(options):
        if options[index] in skip:
            index += 2
            continue
        kept.append(options[index])
        index += 1
    return " ".join(kept) or UVICORN


def print_report(report):
    print(f"\nuvicorn : {report['uvicorn']}")
    for label in ("cold", "load"):
        title = "Première visite (serveur neuf)" if label == "cold" else "Sous charge"
        print(f"\n{title}")
        print(f"{'route':34} {'n':>6} {'p50':>8} {'p95':>8} {'max':>8}")
        for name, row in report[label].items():
            print(f"{name:34} {row['n']:6} {row['p50']:8.0f} {row['p95']:8.0f} {row['max']:8.0f}")
        print("erreurs :", report[f"{label}_errors"] or "aucune")


def passes(report, args):
    failures = []
    load = report["load"]
    if args.max_home_p95 is not None:
        for name in map(route_name, ["/", *HOME_API]):
            if name in load and load[name]["p95"] > args.max_home_p95:
                failures.append(f"{name} p95 {load[name]['p95']} ms > {args.max_home_p95} ms")
    page = load.get("PAGE ACCUEIL COMPLÈTE")
    if args.max_page_p95 is not None and page and page["p95"] > args.max_page_p95:
        failures.append(f"page complète p95 {page['p95']} ms > {args.max_page_p95} ms")
    errors = sum(report["load_errors"].values()) + sum(report["cold_errors"].values())
    if args.max_errors is not None and errors > args.max_errors:
        failures.append(f"{errors} erreurs > {args.max_errors}")
    for failure in failures:
        print("ÉCHEC :", failure)
    return not failures


if __name__ == "__main__":
    main()
