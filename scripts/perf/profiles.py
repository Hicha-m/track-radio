"""Load, stress, spike and soak profiles against a real server on a synthetic database.

Visitors reload the home page (and its API calls) while searchers use the search,
as in run.py, with the ranking preparer running. The server and the preparer can
be started under resource limits (production: 1/8 of a core, little memory):

    python scripts/perf/profiles.py /tmp/perf.db --profile stress \\
        --server-prefix "systemd-run --user --scope -q -p CPUQuota=50% -p MemoryMax=512M"

CPU time and resident memory of both process trees are sampled every 2 s. The
report (JSON with --output) lists latencies by phase and resources; exit 1 when a
threshold of the profile fails.

- load:   --visitors for --seconds; page p95 and error rate under their limits.
- stress: visitors by steps (--steps); capacity = last step within the limits,
          breaking point = the first beyond; fails under --min-visitors.
- spike:  a few visitors, then --spike-visitors at once, then a few again; only
          controlled refusals (503, 429) during the spike, never a 500, a timeout
          or a reset connection; latency back under its limit afterwards.
- soak:   --visitors for a long --seconds; memory growth between the first and
          the last quarter under --max-rss-growth-mb, latency not drifting.
"""

import argparse
import asyncio
import json
import os
import random
import re
import shlex
import signal
import statistics
import subprocess
import sys
import time
from contextlib import contextmanager
from functools import partial
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))

from journey import journey  # noqa: E402
from run import (  # noqa: E402
    PREPARE_ONCE,
    PREPARER,
    ROOT,
    Recorder,
    dockerfile_options,
    free_port,
    searcher,
    stations_of,
    visitor,
    wait_ready,
)

SETTINGS = (
    "DATABASE_URL",
    "ADMIN_TOKEN",
    "PYTHONPATH",
    "HEAVY_REQUESTS_PER_MINUTE",
    "MALLOC_ARENA_MAX",
)
PAGE = "PAGE ACCUEIL COMPLÈTE"
TICK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def tree(pid):
    """The process and all its descendants (a resource-limit prefix may fork)."""
    children = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
                children.setdefault(int(fields[1]), []).append(int(entry.name))
            except (OSError, IndexError, ValueError):
                continue
    found, pending = [], [pid]
    while pending:
        current = pending.pop()
        found.append(current)
        pending.extend(children.get(current, []))
    return found


def usage(pid):
    """(CPU seconds, anonymous resident MiB) of a process tree.

    RssAnon, not VmRSS: pages of the database mapped in memory (mmap) count in
    VmRSS and grow while the cache warms; a leak shows in anonymous memory."""
    cpu = rss = 0.0
    for member in tree(pid):
        try:
            fields = Path(f"/proc/{member}/stat").read_text().rsplit(")", 1)[1].split()
            cpu += (int(fields[11]) + int(fields[12])) / TICK
            for line in Path(f"/proc/{member}/status").read_text().splitlines():
                if line.startswith("RssAnon:"):
                    rss += int(line.split()[1]) / 1024
        except (OSError, IndexError, ValueError):
            continue
    return cpu, rss


class Sampler:
    def __init__(self, processes):
        self.processes, self.samples = processes, []

    async def run(self, stop):
        while not stop.is_set():
            sample = {"t": time.monotonic()}
            for name, process in self.processes.items():
                if process is not None:
                    sample[name] = usage(process.pid)
            self.samples.append(sample)
            try:
                await asyncio.wait_for(stop.wait(), 2)
            except TimeoutError:
                pass

    def summary(self):
        result = {}
        for name in self.processes:
            points = [s[name] for s in self.samples if name in s]
            if len(points) < 2:
                continue
            elapsed = self.samples[-1]["t"] - self.samples[0]["t"]
            memory = [p[1] for p in points]
            step = max(1, len(memory) // 24)
            result[name] = {
                "cpu_percent": round(100 * (points[-1][0] - points[0][0]) / max(elapsed, 1), 1),
                "rss_mib_max": round(max(memory), 1),
                "rss_growth_mib": round(rss_growth(memory), 1),
                # A leak keeps growing to the end; bounded caches level off.
                "rss_late_growth_mib": round(late_growth(memory), 1),
                "rss_series_mib": [round(value, 1) for value in memory[::step]],
            }
        return result


def rss_growth(values):
    """Median of the last quarter minus median of the first quarter (after warm-up)."""
    if len(values) < 8:
        return 0.0
    quarter = max(2, len(values) // 4)
    return statistics.median(values[-quarter:]) - statistics.median(values[quarter : 2 * quarter])


def late_growth(values):
    """Growth over the second half only: what is still growing at the end."""
    if len(values) < 8:
        return 0.0
    quarter = max(2, len(values) // 4)
    return statistics.median(values[-quarter:]) - statistics.median(
        values[2 * quarter : 3 * quarter]
    )


def phase_summary(recorder):
    requests = sum(len(v) for name, v in recorder.samples.items() if not name.isupper())
    errors = sum(recorder.errors.values())
    page = recorder.summary().get(PAGE, {})
    return {
        "requests": requests,
        "errors": errors,
        "error_rate": round(errors / requests, 4) if requests else 1.0,
        "page_p95_ms": page.get("p95"),
        "page_p50_ms": page.get("p50"),
        "routes": recorder.summary(),
        "top_errors": dict(sorted(recorder.errors.items(), key=lambda e: -e[1])[:4]),
        # Refusals the server chose (503 over its concurrency limit, 429 rate limit)
        # versus failures: 500s, timeouts, connections reset.
        "uncontrolled_errors": sum(
            n for key, n in recorder.errors.items() if key.rsplit(" ", 1)[1] not in {"503", "429"}
        ),
    }


def within(phase, args):
    return (
        phase["page_p95_ms"] is not None
        and phase["page_p95_ms"] <= args.max_page_p95
        and phase["error_rate"] <= args.max_error_rate
    )


def breaking_point(steps):
    """(capacity, breaking step) from [(visitors, passed)] in increasing order."""
    capacity = None
    for visitors, passed in steps:
        if not passed:
            return capacity, visitors
        capacity = visitors
    return capacity, None


async def any_crowd(
    base, stations, artwork, visitors, seconds, rng, searchers=0, varied=False, network=None
):
    recorder = Recorder()
    deadline = time.monotonic() + seconds
    if network is not None:
        await asyncio.gather(
            *(journey(recorder, base, stations, deadline, rng, network) for _ in range(visitors))
        )
        return recorder
    await asyncio.gather(
        *(
            visitor(recorder, base, stations, artwork, deadline, rng, varied)
            for _ in range(visitors)
        ),
        *(searcher(recorder, base, deadline, rng) for _ in range(searchers)),
    )
    return recorder


async def campaign(args, base, stations, processes):
    rng = random.Random(args.seed)
    crowd = partial(any_crowd, varied=args.varied, network=args.journey)
    stop = asyncio.Event()
    sampler = Sampler(processes)
    sampling = asyncio.create_task(sampler.run(stop))
    phases, verdicts = {}, []
    # Warm-up, not measured: first imports, caches and database pages.
    await crowd(base, stations, args.artwork, 2, args.warmup, rng)
    try:
        if args.profile == "load":
            phase = phase_summary(
                await crowd(base, stations, args.artwork, args.visitors, args.seconds, rng, 2)
            )
            phases["load"] = phase
            if args.journey is not None:
                phases["actions"] = {k: v for k, v in phase["routes"].items() if k.isupper()}
            verdicts.append(("load within limits", within(phase, args)))
        elif args.profile == "stress":
            steps = []
            for visitors in args.steps:
                phase = phase_summary(
                    await crowd(
                        base,
                        stations,
                        args.artwork,
                        visitors,
                        args.step_seconds,
                        rng,
                        visitors // 5,
                    )
                )
                phases[f"{visitors} visitors"] = phase
                steps.append((visitors, within(phase, args)))
                if not steps[-1][1]:
                    break
            capacity, breaking = breaking_point(steps)
            phases["capacity"] = {"visitors": capacity, "breaking_point": breaking}
            verdicts.append(
                (f"capacity >= {args.min_visitors}", (capacity or 0) >= args.min_visitors)
            )
        elif args.profile == "spike":
            phases["before"] = phase_summary(await crowd(base, stations, args.artwork, 2, 15, rng))
            spike = phase_summary(
                await crowd(base, stations, args.artwork, args.spike_visitors, args.seconds, rng)
            )
            phases["spike"] = spike
            after = phase_summary(await crowd(base, stations, args.artwork, 2, 30, rng))
            phases["after"] = after
            verdicts.append(("only controlled refusals", spike["uncontrolled_errors"] == 0))
            verdicts.append(("refusal rate", spike["error_rate"] <= args.spike_errors))
            verdicts.append(("recovered after the spike", within(after, args)))
        elif args.profile == "soak":
            quarter = args.seconds / 4
            for name in ("q1", "q2", "q3", "q4"):
                phases[name] = phase_summary(
                    await crowd(base, stations, args.artwork, args.visitors, quarter, rng, 1)
                )
            first, last = phases["q1"]["page_p95_ms"] or 0, phases["q4"]["page_p95_ms"] or 0
            verdicts.append(("latency does not drift", last <= 1.5 * first + 50))
            verdicts.append(
                (
                    "errors",
                    all(
                        p["error_rate"] <= args.max_error_rate
                        for p in (phases[q] for q in ("q1", "q2", "q3", "q4"))
                    ),
                )
            )
    finally:
        stop.set()
        await sampling
    resources = sampler.summary()
    if args.profile == "soak":
        # Caches fill while warming up; a leak still grows over the second half.
        growth = max((r["rss_late_growth_mib"] for r in resources.values()), default=0)
        limit = args.max_rss_growth_mb
        verdicts.append((f"memory still growing <= {limit} MiB", growth <= limit))
    return phases, resources, verdicts


def limited(prefix, environment, command):
    """The command under its prefix. sudo drops the environment (even with -E on some
    systems), so the settings are given again to the process behind the prefix."""
    settings = [f"{key}={environment[key]}" for key in SETTINGS]
    return [*shlex.split(prefix), "env", *settings, *command]


def require_data(base):
    """A server on an empty database answers /health: measuring it means nothing."""
    status = httpx.get(base + "/api/stations/now-playing", timeout=60).status_code
    if status != 200:
        raise RuntimeError(f"Le serveur ne lit pas la base de mesure (HTTP {status}).")


@contextmanager
def stack(args):
    database = args.database.resolve()
    environment = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{database}",
        "ADMIN_TOKEN": "",
        "PYTHONPATH": str(ROOT),
        "HEAVY_REQUESTS_PER_MINUTE": "0",
        # As in the production image, or the memory measured is not production's.
        "MALLOC_ARENA_MAX": re.search(
            r"^ENV MALLOC_ARENA_MAX=(\d+)$", (ROOT / "Dockerfile").read_text(), re.M
        ).group(1),
    }
    subprocess.run([sys.executable, "-c", PREPARE_ONCE], cwd=ROOT, env=environment, check=True)
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    server = subprocess.Popen(
        limited(
            args.server_prefix,
            environment,
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1"]
            + ["--port", str(port), *shlex.split(dockerfile_options())],
        ),
        cwd=ROOT,
        env=environment,
    )
    preparer = None
    try:
        wait_ready(base, server)
        require_data(base)
        if args.preparer:
            preparer = subprocess.Popen(
                limited(args.preparer_prefix, environment, [sys.executable, "-c", PREPARER]),
                cwd=ROOT,
                env=environment,
            )
        yield base, {"server": server, "preparer": preparer}
    finally:
        for process in (preparer, server):
            if process and process.poll() is None:
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("database", type=Path)
    parser.add_argument("--profile", choices=["load", "stress", "spike", "soak"], default="load")
    parser.add_argument("--seconds", type=float, default=60)
    parser.add_argument("--warmup", type=float, default=20, help="Unmeasured seconds first")
    parser.add_argument("--visitors", type=int, default=10)
    parser.add_argument(
        "--steps", type=lambda v: [int(x) for x in v.split(",")], default=[5, 10, 20, 40, 80, 160]
    )
    parser.add_argument("--step-seconds", type=float, default=30)
    parser.add_argument("--spike-visitors", type=int, default=100)
    parser.add_argument(
        "--spike-errors", type=float, default=1.0, help="Refusal rate allowed (503/429)"
    )
    parser.add_argument("--max-page-p95", type=float, default=2000, help="milliseconds")
    parser.add_argument("--max-error-rate", type=float, default=0.01)
    parser.add_argument("--min-visitors", type=int, default=10)
    parser.add_argument("--max-rss-growth-mb", type=float, default=15)
    parser.add_argument("--server-prefix", default="", help="Command prefix: resource limits")
    parser.add_argument("--preparer-prefix", default="", help="Command prefix: resource limits")
    parser.add_argument("--no-preparer", dest="preparer", action="store_false")
    parser.add_argument("--no-artwork", dest="artwork", action="store_false")
    parser.add_argument(
        "--varied", action="store_true", help="Own period, stations and hidden titles per visit"
    )
    parser.add_argument(
        "--journey",
        type=float,
        metavar="NETWORK_MS",
        help="Realistic two-minute visits (journey.py), with this network delay per request",
    )
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    with stack(args) as (base, processes):
        phases, resources, verdicts = asyncio.run(
            campaign(args, base, stations_of(args.database.resolve()), processes)
        )
    report = {
        "profile": args.profile,
        "limits": {"server": args.server_prefix, "preparer": args.preparer_prefix},
        "phases": phases,
        "resources": resources,
        "verdicts": {name: passed for name, passed in verdicts},
    }
    print(json.dumps(report, ensure_ascii=False, indent=1))
    if args.output:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=1))
    return 0 if all(passed for _name, passed in verdicts) else 1


if __name__ == "__main__":
    sys.exit(main())
