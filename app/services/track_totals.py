# ruff: noqa: S608 (constant names only)
"""Totals by title and station, kept exact by SQLite triggers on plays.

Searching or listing titles reads this small table (one row per title and station)
instead of grouping every play of the history. Triggers cover ORM writes, bulk SQL,
imports, corrections and archive deletions alike."""

KEY = "station_id, track_id, artist, title"
COLUMNS = ("station_id", "track_id", "artist", "title", "detected_at")


def _same(table, row):
    # IS, not =: identity and artist may be NULL.
    return (
        f"{table}.track_id IS {row}.track_id AND {table}.station_id = {row}.station_id "
        f"AND {table}.artist IS {row}.artist AND {table}.title = {row}.title"
    )


def _added(row):
    return (
        f"UPDATE track_totals SET plays = plays + 1, "
        f"first_at = min(first_at, {row}.detected_at), "
        f"last_at = max(last_at, {row}.detected_at) WHERE {_same('track_totals', row)}; "
        f"INSERT INTO track_totals ({KEY}, plays, first_at, last_at) "
        f"SELECT {row}.station_id, {row}.track_id, {row}.artist, {row}.title, 1, "
        f"{row}.detected_at, {row}.detected_at WHERE changes() = 0;"
    )


def _removed(row):
    def edge(column, order):
        # Another play becomes the first (or last) one: found by index, in order.
        return (
            f"{column} = CASE WHEN {column} = {row}.detected_at THEN "
            f"(SELECT p.detected_at FROM plays p WHERE {_same('p', row)} "
            f"ORDER BY p.detected_at {order} LIMIT 1) ELSE {column} END"
        )

    same = _same("track_totals", row)
    return (
        f"UPDATE track_totals SET plays = plays - 1, {edge('first_at', 'ASC')}, "
        f"{edge('last_at', 'DESC')} WHERE {same}; "
        f"DELETE FROM track_totals WHERE {same} AND plays <= 0;"
    )


def install(connection):
    if connection.dialect.name != "sqlite":
        return
    changed = " OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in COLUMNS)
    for name, operation, condition, body in (
        ("insert", "INSERT", "", _added("NEW")),
        ("delete", "DELETE", "", _removed("OLD")),
        (
            "update",
            f"UPDATE OF {', '.join(COLUMNS)}",
            f"WHEN {changed}",
            _removed("OLD") + " " + _added("NEW"),
        ),
    ):
        connection.exec_driver_sql(
            f"CREATE TRIGGER IF NOT EXISTS plays_totals_{name} AFTER {operation} ON plays "
            f"{condition} BEGIN {body} END"
        )


def uninstall(connection):
    if connection.dialect.name != "sqlite":
        return
    for name in ("insert", "delete", "update"):
        connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS plays_totals_{name}")


def backfill(connection):
    connection.exec_driver_sql("DELETE FROM track_totals")
    # Grouped in the order of ix_plays_chart_cover: the plays' wide rows are not read.
    connection.exec_driver_sql(
        f"INSERT INTO track_totals ({KEY}, plays, first_at, last_at) "  # noqa: S608
        f"SELECT {KEY}, count(*), min(detected_at), max(detected_at) FROM plays "
        "GROUP BY artist, title, station_id, track_id"
    )
