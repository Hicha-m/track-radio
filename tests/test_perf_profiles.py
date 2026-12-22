"""The verdicts of the load, stress, spike and soak profiles (scripts/perf/profiles.py)."""

import importlib.util
import os
import subprocess
import sys
import time
from argparse import Namespace
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("profiles", ROOT / "scripts/perf/profiles.py")
profiles = importlib.util.module_from_spec(spec)
spec.loader.exec_module(profiles)


def test_breaking_point_is_the_first_failing_step():
    assert profiles.breaking_point([(5, True), (10, True), (20, False)]) == (10, 20)
    assert profiles.breaking_point([(5, False)]) == (None, 5)
    assert profiles.breaking_point([(5, True), (10, True)]) == (10, None)


def test_a_cache_filling_up_is_not_a_leak_but_a_steady_climb_is():
    warming = [100 + min(n, 40) for n in range(80)]  # Fills over the first half, then flat.
    leaking = [100 + n for n in range(80)]  # One MiB per sample, to the end.
    assert profiles.rss_growth(warming) >= 5 and profiles.late_growth(warming) == 0
    assert profiles.late_growth(leaking) >= 15
    assert profiles.rss_growth([1, 2, 3]) == profiles.late_growth([1, 2, 3]) == 0


def test_limits_on_latency_and_errors():
    args = Namespace(max_page_p95=2000, max_error_rate=0.01)
    assert profiles.within({"page_p95_ms": 1999, "error_rate": 0.01}, args)
    assert not profiles.within({"page_p95_ms": 2001, "error_rate": 0}, args)
    assert not profiles.within({"page_p95_ms": 100, "error_rate": 0.02}, args)
    assert not profiles.within({"page_p95_ms": None, "error_rate": 0}, args)


def test_refusals_are_told_apart_from_failures():
    recorder = profiles.Recorder()
    recorder.samples = {"/": [10.0] * 10, profiles.PAGE: [20.0]}
    recorder.errors = {"/ 503": 3, "/api/x 429": 1, "/api/y 500": 2, "/ ReadTimeout": 1}
    summary = profiles.phase_summary(recorder)
    assert summary["errors"] == 7 and summary["uncontrolled_errors"] == 3
    assert summary["error_rate"] == 0.7


def test_resources_of_a_process_tree_are_measured():
    if not Path("/proc/self/stat").exists():
        return
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; data = bytearray(30_000_000); time.sleep(5)"]
    )
    try:
        time.sleep(1)
        cpu, rss = profiles.usage(os.getpid())
        assert child.pid in profiles.tree(os.getpid())
        assert rss >= 30 and cpu > 0
    finally:
        child.kill()
        child.wait()


def test_settings_reach_the_server_behind_a_prefix_that_drops_the_environment():
    environment = {key: "" for key in profiles.SETTINGS} | {"DATABASE_URL": "sqlite:///x.db"}
    command = profiles.limited(
        "env -i",  # What sudo did on the CI runner: every request then failed.
        environment,
        [sys.executable, "-c", "import os; print(os.environ['DATABASE_URL'])"],
    )
    output = subprocess.run(command, capture_output=True, text=True, check=True).stdout
    assert output.strip() == "sqlite:///x.db"


def test_a_server_that_cannot_read_the_database_is_not_measured(monkeypatch):
    monkeypatch.setattr(profiles.httpx, "get", lambda *a, **k: httpx.Response(500))
    with pytest.raises(RuntimeError):
        profiles.require_data("http://test")
    monkeypatch.setattr(profiles.httpx, "get", lambda *a, **k: httpx.Response(200))
    profiles.require_data("http://test")
