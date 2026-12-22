"""Export/import JSONL gzip, sans supprimer ni modifier la base source."""

import argparse
import gzip
import json
from datetime import datetime
from pathlib import Path

from sqlalchemy import JSON, Column, DateTime, MetaData, Table, func, insert, inspect, null, select

from app.database import engine
from app.models import (
    CollectionEvent,
    CollectionStatus,
    GlobalExclusion,
    MediaDiscovery,
    Play,
    ServiceQuota,
    Station,
    TrackMetadata,
    WorkerEvent,
    WorkerState,
    YouTubeMatch,
)
from app.services.packed_json import PackedJSON

TABLES = {
    "stations": Station.__table__,
    "plays": Play.__table__,
    "track_metadata": TrackMetadata.__table__,
    "global_exclusions": GlobalExclusion.__table__,
    "youtube_matches": YouTubeMatch.__table__,
    "media_discovery": MediaDiscovery.__table__,
    "service_quotas": ServiceQuota.__table__,
    "worker_states": WorkerState.__table__,
    "worker_events": WorkerEvent.__table__,
    "collection_status": CollectionStatus.__table__,
    "collection_events": CollectionEvent.__table__,
}
OPTIONAL_TABLES = set(TABLES) - {"stations", "plays"}


def export_data(path):
    counts = {}
    with engine.connect() as connection, gzip.open(path, "xt", encoding="utf-8") as output:
        if engine.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN")
        elif engine.dialect.name == "postgresql":
            connection = connection.execution_options(isolation_level="REPEATABLE READ")
        connection = connection.execution_options(yield_per=250)
        for name in TABLES:
            if not inspect(connection).has_table(name):
                if name in OPTIONAL_TABLES:
                    continue  # Backup an installation from before metadata migration.
                raise ValueError(f"Table manquante : {name}")
            counts[name] = 0
            # A current binary can also back up a database awaiting migrations.
            present = {c["name"] for c in inspect(connection).get_columns(name)}
            packed = [
                Column(c.name, PackedJSON)
                for c in TABLES[name].columns
                if isinstance(c.type, PackedJSON) and c.name in present
            ]
            actual = Table(name, MetaData(), *packed, autoload_with=connection)
            for row in connection.execute(select(actual)).mappings().yield_per(250):
                output.write(json.dumps({"table": name, "row": dict(row)}, default=str) + "\n")
                counts[name] += 1
        output.write(json.dumps({"counts": counts}) + "\n")
    print(json.dumps(counts))


def import_data(path):
    if engine.dialect.name != "sqlite":
        raise ValueError("La destination doit être SQLite.")
    counts = {name: 0 for name in TABLES}
    manifest = None
    with engine.begin() as connection:
        for table in TABLES.values():
            if connection.scalar(select(func.count()).select_from(table)):
                raise ValueError("Import refusé : la destination contient déjà des données.")
        with gzip.open(path, "rt", encoding="utf-8") as source:
            for line in source:
                record = json.loads(line)
                if "counts" in record:
                    manifest = record["counts"]
                    continue
                if manifest is not None:
                    raise ValueError("Export invalide : données après le manifeste.")
                table = TABLES[record["table"]]
                row = record["row"]
                if table.name == "plays":
                    from app.services.track_identity import identity

                    row["track_id"] = identity(row.get("artist"), row["title"])
                elif table.name == "stations":
                    row.setdefault("config_enabled", row.get("enabled", True))
                elif table.name == "track_metadata":
                    row.setdefault("lyrics_status", "matched" if row.get("lyrics") else "pending")
                    row.setdefault(
                        "primary_genre", ((row.get("selected") or {}).get("genres") or [None])[0]
                    )
                for column in table.columns:
                    if isinstance(column.type, DateTime) and row.get(column.name):
                        row[column.name] = datetime.fromisoformat(row[column.name])
                    elif isinstance(column.type, JSON) and row.get(column.name, 0) is None:
                        # SQL NULL as exported, not the JSON text 'null'.
                        row[column.name] = null()
                connection.execute(insert(table), row)
                counts[table.name] += 1
        # Older archives contain only stations and plays. Missing metadata is allowed
        # only when there were no metadata rows in the archive.
        if manifest is not None:
            for optional in OPTIONAL_TABLES:
                manifest.setdefault(optional, 0)
        if manifest != counts:
            raise ValueError("Export incomplet : les comptes ne correspondent pas.")
    print(json.dumps(counts))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["export", "import"])
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    (export_data if args.action == "export" else import_data)(args.path)
