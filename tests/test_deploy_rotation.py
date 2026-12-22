"""The deployment script keeps the latest database copies and nothing else is touched."""

import subprocess
from pathlib import Path


def rotation():
    script = Path("scripts/deploy.sh").read_text()
    start = script.index("  keep=${BACKUPS_KEPT:-3}")
    return "set -Eeuo pipefail\n" + script[start : script.index("  # The snapshot, then its")]


def run(root, **environment):
    return subprocess.run(
        ["bash", "-c", rotation()],
        cwd=root,
        env={"PATH": "/usr/bin:/bin", **environment},
        capture_output=True,
        text=True,
    )


def test_only_the_oldest_full_copies_are_removed(tmp_path):
    names = [f"2026122{n}T010203Z" for n in range(6)]
    for name in names:
        (tmp_path / "backups" / name).mkdir(parents=True)
        (tmp_path / "backups" / name / "database.sqlite").write_text("copy")
        (tmp_path / "backups" / name / ".env").write_text("configuration")
    (tmp_path / "backups" / "manual").mkdir()
    (tmp_path / "backups" / "manual" / "database.sqlite").write_text("mine")
    # An interrupted copy does not count as one of the copies kept.
    (tmp_path / "backups" / "20261230T010203Z").mkdir()
    (tmp_path / "backups" / "20261230T010203Z" / "database.sqlite").touch()
    assert run(tmp_path).returncode == 0
    left = [n for n in names if (tmp_path / "backups" / n / "database.sqlite").exists()]
    assert left == names[-3:]
    assert (tmp_path / "backups" / "manual" / "database.sqlite").exists()
    assert all((tmp_path / "backups" / n / ".env").exists() for n in names)


def test_at_least_one_copy_is_always_kept(tmp_path):
    (tmp_path / "backups").mkdir()
    assert run(tmp_path).returncode == 0  # First deployment: nothing to rotate.
    assert run(tmp_path, BACKUPS_KEPT="0").returncode != 0
