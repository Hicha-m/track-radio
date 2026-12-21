"""No SQL on an event loop: one query waiting for SQLite's lock (up to 5 s) froze
every request of the API, or every station of the collector (December 2026).

Static check of every coroutine of the application: database calls belong in a
synchronous function run with asyncio.to_thread (nested functions are allowed)."""

import ast
from pathlib import Path

import pytest

pytestmark = [pytest.mark.regression, pytest.mark.sanity]

APP = Path(__file__).resolve().parents[2] / "app"
SESSION_METHODS = {"execute", "scalar", "scalars", "get", "commit", "flush", "add", "delete"}
SESSION_NAMES = {"db", "session", "source_db", "writer"}
FACTORIES = {"factory", "session_factory", "SessionLocal"}
# Administration routes still querying on the event loop; rare, admin only. This
# list may only shrink: move a route's database work to a thread, then remove it.
KNOWN = {
    ("catalog_api.py", "video_search"),
    ("catalog_api.py", "video_link"),
    ("catalog_api.py", "spotify_match"),
    ("catalog_api.py", "search"),
    ("catalog_api.py", "candidate_artwork"),
    ("catalog_api.py", "candidate_lyrics"),
    ("catalog_api.py", "complete_metadata"),
    ("catalog_api.py", "candidate_preview"),
}


def own_body(function):
    """Nodes of a coroutine, without nested function definitions (run in threads)."""
    pending = list(function.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def database_calls(function):
    for node in own_body(function):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in SESSION_METHODS
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in SESSION_NAMES
        ):
            yield node.lineno
        if isinstance(node, ast.With) and any(
            isinstance(item.context_expr, ast.Call)
            and ast.unparse(item.context_expr.func) in FACTORIES
            and any(
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr in SESSION_METHODS
                for statement in node.body
                for child in ast.walk(statement)
                if not isinstance(child, ast.Await)
            )
            for item in node.items
        ):
            yield node.lineno


def offenders():
    found = {}
    for path in sorted(APP.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef):
                lines = list(database_calls(node))
                if lines:
                    found[(path.name, node.name)] = lines
    return found


def test_coroutines_run_no_sql_on_the_event_loop():
    found = offenders()
    new = {key: lines for key, lines in found.items() if key not in KNOWN}
    assert not new, f"SQL on the event loop, move it to asyncio.to_thread: {new}"


def test_the_list_of_known_exceptions_only_shrinks():
    stale = KNOWN - set(offenders())
    assert not stale, f"fixed, remove from KNOWN: {sorted(stale)}"


def test_the_check_detects_a_query_in_a_coroutine():
    source = (
        "async def route(db):\n"
        "    db.execute('x')\n"
        "    def inside():\n"
        "        db.commit()\n"
        "    return inside\n"
    )
    function = ast.parse(source).body[0]
    assert list(database_calls(function)) == [2]
