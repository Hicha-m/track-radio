"""Complete journeys in a real browser: each tests/browser_*.py scenario starts its
own server on a temporary database and drives Chromium (Playwright), desktop and
mobile. Run with `pytest -m e2e` once `playwright install chromium` was done."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCENARIOS = sorted(path.stem for path in (ROOT / "tests").glob("browser_*.py"))
HELPERS = {"browser_prepared"}  # Imported by scenarios, not a journey.


def test_every_scenario_is_run():
    assert len(SCENARIOS) - len(HELPERS) >= 21


@pytest.mark.parametrize("scenario", [s for s in SCENARIOS if s not in HELPERS])
def test_journey(scenario):
    environment = {key: value for key, value in os.environ.items() if key != "DATABASE_URL"}
    result = subprocess.run(
        [sys.executable, "-m", f"tests.{scenario}"],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=900,
    )
    tail = "\n".join((result.stdout + result.stderr).splitlines()[-40:])
    assert result.returncode == 0, f"{scenario} failed:\n{tail}"
