"""Read-only: what fills the database. Counts and average sizes, never contents.

Sizes are estimated from sampled rows: a complete scan would read the whole file
from a slow disk."""

import json
import os
import sys
import time

sys.path.insert(0, os.getcwd())

from app.database import engine  # noqa: E402

SAMPLES = 40
report = {}
with engine.connect() as connection:

    def run(sql, *values):
        return connection.exec_driver_sql(sql, values)

    report["pages"] = run("PRAGMA page_count").scalar()
    report["free_pages"] = run("PRAGMA freelist_count").scalar()
    tables = [r[0] for r in run("SELECT name FROM sqlite_master WHERE type='table'")]
    for table in tables:
        if table.startswith("sqlite_"):
            continue
        columns = [r[1] for r in run(f'PRAGMA table_info("{table}")')]
        try:
            low, high = run(f'SELECT min(rowid), max(rowid) FROM "{table}"').one()  # noqa: S608
        except Exception:  # noqa: S112
            continue
        if low is None:
            continue
        # Evenly spread short runs of rows found by rowid.
        step = max(1, (high - low) // SAMPLES)
        ids = set()
        for start in range(low, high + 1, step):
            ids.update(
                r[0]
                for r in run(
                    f'SELECT rowid FROM "{table}" WHERE rowid >= ? ORDER BY rowid LIMIT 5',  # noqa: S608
                    start,
                )
            )
        marks = ",".join("?" * len(ids))
        sizes = run(
            "SELECT "  # noqa: S608
            + ",".join(f'avg(length(CAST("{c}" AS BLOB)))' for c in columns)
            + f' FROM "{table}" WHERE rowid IN ({marks})',  # noqa: S608
            *ids,
        ).one()
        report[table] = {
            "rowids": [low, high],
            "bytes": {c: round(s) for c, s in zip(columns, sizes, strict=True) if s and s >= 8},
        }
    started = time.monotonic()
    report["plays_count"] = run("SELECT count(*) FROM plays").scalar()
    report["count_seconds"] = round(time.monotonic() - started, 1)
    report["plays_dates"] = list(run("SELECT min(detected_at), max(detected_at) FROM plays").one())
    report["indexes"] = [
        r[0] for r in run("SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")
    ]
print(json.dumps(report, indent=1))
