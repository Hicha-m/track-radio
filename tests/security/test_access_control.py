"""Every administration route refuses visitors, forged sessions and forged requests."""

import re

import pytest
from fastapi.routing import APIRoute

from app.admin_sessions import COOKIE, require_admin
from app.main import app

from .conftest import ORIGIN, login

UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


def application_routes():
    """Every endpoint, including those of included routers (FastAPI wraps them)."""
    for route in app.routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "effective_candidates"):
            yield from route.effective_candidates()


def protected_routes():
    """Routes depending on require_admin, found in the application itself."""

    def needs_admin(dependant):
        return any(d.call is require_admin or needs_admin(d) for d in dependant.dependencies)

    for route in application_routes():
        if getattr(route, "dependant", None) and needs_admin(route.dependant):
            path = re.sub(r"\{[^}]+\}", "1", route.path)
            for method in route.methods:
                yield method, path


ROUTES = sorted(set(protected_routes()))


def test_administration_routes_are_found():
    assert len(ROUTES) >= 25
    assert ("POST", "/api/admin/exclusions") in ROUTES


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_visitors_are_refused(secure_client, method, path):
    response = secure_client.request(method, path, json={}, headers=ORIGIN)
    assert response.status_code in {401, 403}, (method, path, response.status_code)


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_forged_session_cookies_are_refused(secure_client, method, path):
    for forged in ("x", "a" * 64, "a" * 101, "' OR 1=1 --"):
        secure_client.cookies.set(COOKIE, forged, domain="testserver")
        response = secure_client.request(method, path, json={}, headers=ORIGIN)
        assert response.status_code in {401, 403}, (method, path, forged)
    secure_client.cookies.clear()


@pytest.mark.parametrize(("method", "path"), [r for r in ROUTES if r[0] in UNSAFE])
def test_changes_without_csrf_token_or_from_another_site_are_refused(secure_client, method, path):
    token = login(secure_client).json()["csrf_token"]
    for headers in (
        ORIGIN,
        {**ORIGIN, "X-CSRF-Token": "wrong"},
        {"Origin": "https://evil.example", "X-CSRF-Token": token},
        {**ORIGIN, "X-CSRF-Token": token, "Sec-Fetch-Site": "cross-site"},
    ):
        response = secure_client.request(method, path, json={}, headers=headers)
        assert response.status_code == 403, (method, path, headers)


def test_session_cookie_cannot_be_read_by_scripts_or_sent_cross_site(secure_client):
    cookie = login(secure_client).headers["set-cookie"]
    assert cookie.startswith(f"{COOKIE}=")
    flags = {part.strip().lower() for part in cookie.split(";")}
    assert {"httponly", "secure", "samesite=strict", "path=/"} <= flags
    assert not any(part.startswith("domain=") for part in flags)


def test_login_requires_its_header_its_origin_and_the_right_key(secure_client):
    body = {"token": "test-admin-token"}
    assert secure_client.post("/api/admin/login", json=body, headers=ORIGIN).status_code == 403
    evil = {"Origin": "https://evil.example", "X-Admin-Login": "1"}
    assert secure_client.post("/api/admin/login", json=body, headers=evil).status_code == 403
    wrong = secure_client.post(
        "/api/admin/login", json={"token": "wrong"}, headers={**ORIGIN, "X-Admin-Login": "1"}
    )
    assert wrong.status_code == 401 and "test-admin-token" not in wrong.text


def test_password_guessing_is_throttled(secure_client):
    statuses = [
        secure_client.post(
            "/api/admin/login",
            json={"token": f"guess-{n}"},
            headers={**ORIGIN, "X-Admin-Login": "1"},
        ).status_code
        for n in range(8)
    ]
    assert statuses[:5] == [401] * 5 and set(statuses[5:]) == {429}
    # Even the right key waits once the budget is spent.
    assert (
        login.__name__
        and secure_client.post(
            "/api/admin/login",
            json={"token": "test-admin-token"},
            headers={**ORIGIN, "X-Admin-Login": "1"},
        ).status_code
        == 429
    )


def test_logout_revokes_the_session_on_the_server(secure_client):
    response = login(secure_client)
    cookie = secure_client.cookies.get(COOKIE)
    headers = {**ORIGIN, "X-CSRF-Token": response.json()["csrf_token"]}
    assert secure_client.get("/api/admin/exclusions").status_code == 200
    assert secure_client.post("/api/admin/logout", json={}, headers=headers).status_code == 200
    secure_client.cookies.set(COOKIE, cookie, domain="testserver")
    assert secure_client.get("/api/admin/exclusions").status_code == 401


def test_no_administration_path_is_left_unprotected():
    """A new route under /api/admin that forgets require_admin fails here."""
    public = {"/api/admin/session", "/api/admin/login"}
    protected = {path for _method, path in ROUTES}
    for route in application_routes():
        path = re.sub(r"\{[^}]+\}", "1", route.path)
        if path.startswith("/api/admin") and path not in public:
            assert path in protected, f"{route.path} is not protected"
