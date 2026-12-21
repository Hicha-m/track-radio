"""SQLite triggers recording every change of a play's ranking key.

They cover ORM writes, bulk SQL, imports, corrections and archive deletions alike:
the preparer applies these changes instead of recounting whole periods."""

COLUMNS = "detected_at, station_id, track_id, artist, title"
KEY_COLUMNS = ("station_id", "track_id", "artist", "title", "detected_at")


def _row(prefix, delta):
    values = ", ".join(f"{prefix}.{c}" for c in COLUMNS.split(", "))
    return f"INSERT INTO ranking_changes ({COLUMNS}, delta) VALUES ({values}, {delta});"


def install(connection):
    if connection.dialect.name != "sqlite":
        return
    # Corrections that leave the key unchanged (last_seen_at, raw metadata) log nothing.
    changed = " OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in KEY_COLUMNS)
    for name, operation, condition, body in (
        ("insert", "INSERT", "", _row("NEW", 1)),
        ("delete", "DELETE", "", _row("OLD", -1)),
        (
            "update",
            f"UPDATE OF {', '.join(KEY_COLUMNS)}",
            f"WHEN {changed}",
            _row("OLD", -1) + " " + _row("NEW", 1),
        ),
    ):
        connection.exec_driver_sql(
            f"CREATE TRIGGER IF NOT EXISTS plays_ranking_{name} AFTER {operation} ON plays "
            f"{condition} BEGIN {body} END"
        )


def uninstall(connection):
    if connection.dialect.name != "sqlite":
        return
    for name in ("insert", "delete", "update"):
        connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS plays_ranking_{name}")
