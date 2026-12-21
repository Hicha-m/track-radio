"""Content checksums of a SQLite database, table by table, in primary key order."""

import hashlib
import sqlite3


def checksums(path, tables=None):
    with sqlite3.connect(path) as connection:
        names = tables or [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version' ORDER BY name"
            )
        ]
        result = {}
        for name in names:
            digest = hashlib.sha256()
            # Quoted schema names from sqlite_master, not outside input.
            for row in connection.execute(f'SELECT * FROM "{name}" ORDER BY 1'):
                digest.update(repr(row).encode())
            result[name] = digest.hexdigest()
        return result


def healthy(path):
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
