"""The deployment runs only when what production executes changed."""

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "deploy_needed.sh"


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "test@example.invalid")
    git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.py").write_text("x = 1\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "first")
    return tmp_path


@pytest.fixture
def production():
    state = {"revision": None, "status": 200}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"revision": state["revision"], "assets": "x"}).encode()
            self.send_response(state["status"])
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()


def decide(repo, production):
    result = subprocess.run(
        ["bash", str(SCRIPT), production["url"]],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def commit(repo, path, content):
    (repo / path).write_text(content)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", f"change {path}")


def test_tests_or_docs_only_do_not_deploy(repo, production):
    production["revision"] = git(repo, "rev-parse", "HEAD")
    commit(repo, "tests/test_x.py", "def test(): pass\n")
    commit(repo, "README.md", "doc\n")
    assert decide(repo, production) == "deploy=false"


def test_application_changes_deploy(repo, production):
    production["revision"] = git(repo, "rev-parse", "HEAD")
    commit(repo, "app/main.py", "x = 2\n")
    assert decide(repo, production) == "deploy=true"


def test_unknown_unreachable_or_foreign_revision_deploys(repo, production):
    production["revision"] = "0" * 40
    assert decide(repo, production) == "deploy=true"
    production["revision"] = "not-a-revision"
    assert decide(repo, production) == "deploy=true"
    production["status"] = 503
    production["revision"] = git(repo, "rev-parse", "HEAD")
    assert decide(repo, production) == "deploy=true"
    production["status"] = 200
    production["url"] = "http://127.0.0.1:9"
    assert decide(repo, production) == "deploy=true"
