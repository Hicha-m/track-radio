import pytest

ORIGIN = {"Origin": "https://testserver"}


@pytest.fixture
def secure_client(client):
    from app.admin_sessions import _attempts

    client.base_url = "https://testserver"
    _attempts.clear()
    yield client
    _attempts.clear()


def login(client):
    response = client.post(
        "/api/admin/login",
        json={"token": "test-admin-token"},
        headers={**ORIGIN, "X-Admin-Login": "1"},
    )
    assert response.status_code == 200
    return response
