import httpx
from pydantic import SecretStr

from app.config import settings
from app.services import catalog
from scripts import check_lastfm

KEY = "0123456789abcdef0123456789abcdef"
FOUND = {
    "results": {
        "trackmatches": {
            "track": [{"name": "Believe", "artist": "Cher", "url": "https://www.last.fm/x"}]
        }
    }
}


def transport(status, body):
    return httpx.MockTransport(lambda request: httpx.Response(status, json=body))


def run(monkeypatch, capsys, status, body, argv=()):
    monkeypatch.setattr(settings, "lastfm_api_key", SecretStr(KEY))
    catalog._provider_pauses.clear()
    code = check_lastfm.main(list(argv), transport(status, body))
    return code, capsys.readouterr().out


def test_working_search_is_verified(monkeypatch, capsys):
    code, out = run(monkeypatch, capsys, 200, FOUND)
    assert code == 0
    assert out.count("Last.fm production search verified") == 3


def test_invalid_key_is_a_warning_with_status_and_advice_but_no_secret(monkeypatch, capsys):
    error = {"error": 10, "message": f"Invalid API key {KEY} - You must be granted a valid key"}
    code, out = run(monkeypatch, capsys, 403, error)
    assert code == 0
    assert out.startswith("::warning title=Last.fm indisponible::HTTP 403, erreur Last.fm 10")
    assert "nouvelle clé" in out
    assert KEY not in out


def test_strict_mode_fails_and_rate_limit_is_explained(monkeypatch, capsys):
    code, out = run(monkeypatch, capsys, 429, {"error": 29, "message": "Rate limit"}, ["--strict"])
    assert code == 1
    assert "HTTP 429, erreur Last.fm 29" in out and "limite de débit" in out
    catalog._provider_pauses.clear()


def test_empty_results_and_network_errors_never_print_the_request(monkeypatch, capsys):
    code, out = run(monkeypatch, capsys, 200, {"results": {"trackmatches": {"track": []}}})
    assert code == 0 and "LookupError" in out

    def broken(request):
        raise httpx.ConnectError(f"cannot reach {request.url}")

    monkeypatch.setattr(settings, "lastfm_api_key", SecretStr(KEY))
    assert check_lastfm.main([], httpx.MockTransport(broken)) == 0
    out = capsys.readouterr().out
    assert "ConnectError" in out and KEY not in out


def test_pro_only_method_is_explained(monkeypatch, capsys):
    message = "Pro Required - The owner of this API key must have an active Pro subscription"
    code, out = run(monkeypatch, capsys, 403, {"error": 33, "message": message})
    assert code == 0
    assert "HTTP 403, erreur Last.fm 33" in out and "Last.fm Pro" in out
