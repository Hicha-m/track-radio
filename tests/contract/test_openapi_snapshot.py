"""The public API does not lose a route or a parameter by accident.

Additions are fine but must be recorded: run `python -m tests.contract.test_openapi_snapshot`
to rewrite the snapshot, and review the diff."""

import json
from pathlib import Path

SNAPSHOT = Path(__file__).with_name("openapi_routes.json")


def routes():
    from app.main import app

    found = {}
    for path, operations in app.openapi()["paths"].items():
        for method, operation in operations.items():
            parameters = sorted(
                f"{p['in']}:{p['name']}{'!' if p.get('required') else ''}"
                for p in operation.get("parameters", [])
            )
            found[f"{method.upper()} {path}"] = parameters
    return dict(sorted(found.items()))


def test_no_route_or_parameter_was_removed_or_made_required():
    recorded, current = json.loads(SNAPSHOT.read_text()), routes()
    removed = sorted(set(recorded) - set(current))
    assert not removed, f"routes removed: {removed}"
    changed = {
        route: sorted(set(recorded[route]) - set(current[route]))
        for route in recorded
        if set(recorded[route]) - set(current[route])
    }
    assert not changed, f"parameters removed or made required: {changed}"


def test_new_routes_are_recorded():
    recorded, current = json.loads(SNAPSHOT.read_text()), routes()
    assert current == recorded, "API changed: rewrite the snapshot and review the diff"


if __name__ == "__main__":
    SNAPSHOT.write_text(json.dumps(routes(), indent=1) + "\n")
