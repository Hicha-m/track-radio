"""Content checksums of a SQLite database, table by table, in primary key order."""

import hashlib
import json
import sqlite3

from app.services.packed_json import unpack

PACKED = {"candidates", "lyrics_candidates", "attempts"}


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
            rows = connection.execute(f'SELECT * FROM "{name}" ORDER BY 1')
            columns = [column[0] for column in rows.description]
            for row in rows:
                # By column name and decoded: a migration may reorder columns or change
                # how proposals are stored, never what they say.
                content = {
                    key: json.dumps(unpack(value), sort_keys=True) if key in PACKED else value
                    for key, value in zip(columns, row, strict=True)
                }
                digest.update(repr(sorted(content.items())).encode())
            result[name] = digest.hexdigest()
        return result


def healthy(path):
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
