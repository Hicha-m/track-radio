import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.backup_sqlite import backup


def test_live_backup_includes_committed_wal_data_and_preserves_source(tmp_path):
    source_path = tmp_path / "radio.db"
    target_path = tmp_path / "backups" / "radio.snapshot.db"
    target_path.parent.mkdir()
    source = sqlite3.connect(source_path)
    source.execute("PRAGMA journal_mode=WAL")
    source.execute("CREATE TABLE plays (id INTEGER PRIMARY KEY, title TEXT NOT NULL)")
    source.execute("CREATE INDEX plays_title ON plays(title)")
    source.execute("INSERT INTO plays(title) VALUES ('Premier'), ('Rediffusion')")
    source.commit()

    assert backup(source_path, target_path) == 1
    assert stat.S_IMODE(target_path.stat().st_mode) & 0o077 == 0

    with sqlite3.connect(target_path) as snapshot:
        assert snapshot.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert snapshot.execute("SELECT title FROM plays ORDER BY id").fetchall() == [
            ("Premier",),
            ("Rediffusion",),
        ]
        assert snapshot.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='plays_title'"
        ).fetchone() == ("plays_title",)
    assert source.execute("SELECT count(*) FROM plays").fetchone() == (2,)
    source.close()


def test_backup_refuses_existing_destination_without_overwriting_it(tmp_path):
    source_path = tmp_path / "radio.db"
    target_path = tmp_path / "snapshot.db"
    with sqlite3.connect(source_path) as source:
        source.execute("CREATE TABLE plays (title TEXT)")
        source.execute("INSERT INTO plays VALUES ('History retained')")
    target_path.write_bytes(b"existing archive")

    with pytest.raises(FileExistsError):
        backup(source_path, target_path)

    assert target_path.read_bytes() == b"existing archive"


def test_backup_removes_partial_destination_when_source_is_invalid(tmp_path):
    source_path = tmp_path / "not-a-database.db"
    target_path = tmp_path / "snapshot.db"
    source_path.write_text("not sqlite", encoding="utf-8")

    with pytest.raises(sqlite3.DatabaseError):
        backup(source_path, target_path)

    assert not target_path.exists()


def test_backup_cli_can_be_streamed_to_python_stdin(tmp_path):
    source_path = tmp_path / "radio.db"
    target_path = tmp_path / "snapshot.db"
    with sqlite3.connect(source_path) as source:
        source.execute("CREATE TABLE plays (title TEXT)")
        source.execute("INSERT INTO plays VALUES ('Streamed script')")

    result = subprocess.run(
        [sys.executable, "-", str(source_path), str(target_path)],
        input=(Path(__file__).resolve().parents[1] / "scripts/backup_sqlite.py").read_bytes(),
        capture_output=True,
        check=True,
    )

    assert b"Instantan" in result.stdout
    with sqlite3.connect(target_path) as snapshot:
        assert snapshot.execute("SELECT title FROM plays").fetchone() == ("Streamed script",)


WRITER = """
import sqlite3, sys, time
connection = sqlite3.connect(sys.argv[1], timeout=5)
deadline = time.monotonic() + 20
ready = False
while time.monotonic() < deadline:
    connection.execute("INSERT INTO plays(title) VALUES ('Collecte en cours')")
    connection.commit()
    if not ready:
        print("ready", flush=True)
        ready = True
"""


def test_backup_completes_in_one_pass_while_another_process_writes(tmp_path, capsys):
    source_path = tmp_path / "radio.db"
    target_path = tmp_path / "snapshot.db"
    with sqlite3.connect(source_path) as source:
        source.execute("PRAGMA journal_mode=WAL")
        source.execute("CREATE TABLE plays (id INTEGER PRIMARY KEY, title TEXT NOT NULL)")
        source.executemany("INSERT INTO plays(title) VALUES (?)", [("x" * 200,)] * 20_000)
    writer = subprocess.Popen(
        [sys.executable, "-c", WRITER, str(source_path)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert writer.stdout.readline() == "ready\n"
        # Stepped copies are restarted by every concurrent commit and may never finish.
        assert backup(source_path, target_path) == 1
    finally:
        writer.kill()
        writer.wait()

    progress = [line for line in capsys.readouterr().out.splitlines() if "%" in line]
    assert progress == ["Sauvegarde SQLite : 100%"]
    with sqlite3.connect(target_path) as snapshot:
        assert snapshot.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert snapshot.execute("SELECT count(*) FROM plays").fetchone()[0] >= 20_000


def test_deployment_stops_writers_before_the_bounded_snapshot():
    script = (Path(__file__).resolve().parents[1] / "scripts/deploy.sh").read_text()
    stop = script.index('compose stop "${workers[@]}"')
    snapshot = script.index("scripts/backup_sqlite.py")
    assert stop < snapshot
    assert "timeout --kill-after=30 900" in script[stop:snapshot]
    assert 'compose start "${workers[@]}"' in script[snapshot:]


def test_check_beyond_its_budget_keeps_a_bounded_verification(tmp_path, capsys):
    source_path = tmp_path / "radio.db"
    target_path = tmp_path / "snapshot.db"
    with sqlite3.connect(source_path) as source:
        source.execute("PRAGMA journal_mode=WAL")
        source.execute("CREATE TABLE plays (id INTEGER PRIMARY KEY, title TEXT NOT NULL)")
        source.execute("CREATE INDEX plays_title ON plays(title)")
        source.executemany("INSERT INTO plays(title) VALUES (?)", [("x" * 200,)] * 50_000)

    # A zero budget interrupts the full check at once: the deployment is not blocked.
    assert backup(source_path, target_path, check_seconds=0) == 1

    output = capsys.readouterr().out
    assert "contrôle complet interrompu" in output
    with sqlite3.connect(target_path) as snapshot:
        assert snapshot.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert snapshot.execute("SELECT count(*) FROM plays").fetchone() == (50_000,)


def test_bounded_verification_still_refuses_a_truncated_copy(tmp_path):
    from scripts.backup_sqlite import verify

    path = tmp_path / "snapshot.db"
    with sqlite3.connect(path) as database:
        database.execute("CREATE TABLE plays (title TEXT)")
        database.executemany("INSERT INTO plays VALUES (?)", [("x" * 500,)] * 2000)
    with open(path, "r+b") as handle:
        handle.truncate(path.stat().st_size - 4096)
    with sqlite3.connect(path) as database, pytest.raises(sqlite3.DatabaseError):
        verify(database, path, 0)


def test_deployment_gives_the_full_check_a_budget_within_the_timeout():
    script = (Path(__file__).resolve().parents[1] / "scripts/deploy.sh").read_text()
    assert "--check-seconds 420" in script
    assert "timeout --kill-after=30 900" in script
