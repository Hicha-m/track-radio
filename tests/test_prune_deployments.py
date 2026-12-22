"""Run the actual retention script against a temporary directory and a fake Docker."""

import os
import subprocess
from pathlib import Path

SCRIPT = Path("scripts/prune_deployments.sh").resolve()
REPOSITORY = "ghcr.io/example/track-radio"
DOCKER = """#!/usr/bin/env bash
if [[ $2 == ls ]]; then cat "$FAKE/images"; exit; fi
[[ $3 == "$(cat "$FAKE/used")" ]] && exit 1
echo "$3" >> "$FAKE/removed"
"""


def image(number):
    return f"{REPOSITORY}@sha256:{number:064x}"


def archive(root, name, replaced, database="database.sqlite"):
    folder = root / "backups" / name
    folder.mkdir(parents=True)
    (folder / "image.env").write_text(f"RADIO_IMAGE={replaced}\n")
    if database:
        (folder / database).write_text("data")


def prune(root, current, images, used=""):
    (root / "images").write_text("".join(f"{i}\n" for i in images))
    (root / "used").write_text(used)
    docker = root / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text(DOCKER)
    docker.chmod(0o755)
    env = {**os.environ, "PATH": f"{docker.parent}:{os.environ['PATH']}", "FAKE": str(root)}
    subprocess.run(["bash", SCRIPT, current], cwd=root, env=env, check=True, timeout=30)
    removed = root / "removed"
    return (
        sorted(p.name for p in (root / "backups").iterdir()),
        removed.read_text().split() if removed.exists() else [],
    )


def test_only_the_two_newest_snapshots_and_versions_are_kept(tmp_path):
    archive(tmp_path, "20261110T220335Z", image(1), "database.jsonl.gz")
    for day in range(1, 5):
        archive(tmp_path, f"2026120{day}T000000Z", image(day))
    archive(tmp_path, "manual-copy", image(1))
    names, removed = prune(
        tmp_path, image(5), [image(n) for n in range(1, 6)] + [f"{REPOSITORY}@<none>"]
    )
    assert names == ["20261110T220335Z", "20261203T000000Z", "20261204T000000Z", "manual-copy"]
    assert removed == [image(1), image(2), image(3)]


def test_redeploying_the_same_image_keeps_the_real_previous_version(tmp_path):
    archive(tmp_path, "20261201T000000Z", image(1))
    archive(tmp_path, "20261202T000000Z", image(2))
    archive(tmp_path, "20261203T000000Z", image(3))
    names, removed = prune(tmp_path, image(3), [image(n) for n in range(1, 4)])
    assert names == ["20261202T000000Z", "20261203T000000Z"]
    assert removed == [image(1)]


def test_an_image_docker_refuses_to_remove_does_not_stop_the_cleanup(tmp_path):
    archive(tmp_path, "20261201T000000Z", image(3))
    _, removed = prune(tmp_path, image(4), [image(n) for n in range(1, 5)], used=image(1))
    assert removed == [image(2)]


def test_first_deployment_removes_nothing(tmp_path):
    (tmp_path / "backups").mkdir()
    names, removed = prune(tmp_path, image(1), [image(1), image(2)])
    assert names == [] and removed == []
