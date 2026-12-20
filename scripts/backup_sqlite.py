"""Create and verify a consistent SQLite snapshot while the database is live."""

import argparse
import os
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from time import monotonic

# A full structural check reads every page again. On a slow or saturated server it
# could outlast the deployment, which then never happened at all: past this budget
# the snapshot keeps a bounded verification instead.
CHECK_SECONDS = 420.0


def verify(target: sqlite3.Connection, target_path: Path, check_seconds: float) -> bool:
    """Return True after a full quick_check, False after the bounded verification.

    Either way the copy is refused if SQLite reports corruption, if its size does not
    match its page count, or if a table or index cannot be read."""
    result, complete = None, False
    if check_seconds > 0:
        timer = threading.Timer(check_seconds, target.interrupt)
        timer.start()
        try:
            result = target.execute("PRAGMA quick_check").fetchone()
            complete = True
        except sqlite3.OperationalError as error:
            if "interrupt" not in str(error).lower():
                raise
        finally:
            timer.cancel()
    if complete and result != ("ok",):
        raise sqlite3.DatabaseError(f"Contrôle SQLite échoué : {result!r}")
    page_size = target.execute("PRAGMA page_size").fetchone()[0]
    page_count = target.execute("PRAGMA page_count").fetchone()[0]
    if page_size * page_count != target_path.stat().st_size:
        raise sqlite3.DatabaseError("Taille de l’instantané incohérente avec ses pages.")
    if not complete:
        # Open every table and index: their root pages are read and their schema parsed.
        for kind, name in target.execute(
            "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'index')"
        ).fetchall():
            quoted = name.replace('"', '""')
            if kind == "table":
                target.execute(f'SELECT 1 FROM "{quoted}" LIMIT 1').fetchall()
            else:
                target.execute(f'PRAGMA index_info("{quoted}")').fetchall()
    return complete


def backup(source_path: Path, target_path: Path, check_seconds: float = CHECK_SECONDS) -> int:
    source_path = source_path.resolve(strict=True)
    target_path = target_path.resolve()
    if source_path == target_path:
        raise ValueError("La source et la destination doivent être différentes.")
    if target_path.exists():
        raise FileExistsError(target_path)
    if not target_path.parent.is_dir():
        raise FileNotFoundError(target_path.parent)

    source_uri = f"{source_path.as_uri()}?mode=ro"

    # One backup step copies every page under a single read transaction. Stepped copies are
    # restarted by SQLite whenever another connection commits, which never ends on a large
    # database written by the API, the collector and the discovery worker.
    def report(_status: int, remaining: int, total: int) -> None:
        percent = 100 if total == 0 else (total - remaining) * 100 // total
        print(f"Sauvegarde SQLite : {percent}%", flush=True)

    created = False
    try:
        descriptor = os.open(target_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(descriptor)
        created = True
        started = monotonic()
        with closing(sqlite3.connect(source_uri, uri=True)) as source:
            with closing(sqlite3.connect(target_path)) as target:
                source.backup(target, pages=-1, progress=report)
                copied = monotonic() - started
                complete = verify(target, target_path, check_seconds)
                table_count = target.execute(
                    "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
                ).fetchone()[0]
        size = target_path.stat().st_size / 1048576
        print(f"Copie SQLite : {size:.0f} Mio en {copied:.0f} s.", flush=True)
        if complete:
            print(f"Instantané SQLite vérifié ({table_count} tables).", flush=True)
        else:
            print(
                f"Instantané SQLite vérifié ({table_count} tables) : contrôle complet "
                f"interrompu après {check_seconds:.0f} s, taille, tables et index contrôlés.",
                flush=True,
            )
        return table_count
    except BaseException:
        if created:
            target_path.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--check-seconds", type=float, default=CHECK_SECONDS)
    args = parser.parse_args()
    backup(args.source, args.destination, args.check_seconds)
