"""Contract tests for scripts/dora_report.sh.

Each test runs the real script against a stub Datadog API on localhost, so the
assertions cover the shell's control flow and the requests it sends.
"""

import json
import os
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/dora_report.sh"
CURRENT = "gha-replicated-unstable-200-1"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_handler(state):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, obj=None):
            body = b"" if obj is None else json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"null")

        def do_POST(self):
            payload = self.body()
            state["requests"].append(("POST", self.path, payload))
            if self.path == "/api/v2/dora/deployment":
                return self.reply(state["create_status"], {"data": {"id": CURRENT}})
            if self.path == "/api/v2/dora/deployments":
                return self.reply(200, {"data": state["listed"]})
            return self.reply(404)

        def do_PATCH(self):
            payload = self.body()
            state["requests"].append(("PATCH", self.path, payload))
            if state["patch_404s"] > 0:
                state["patch_404s"] -= 1
                return self.reply(404, {"errors": ["Not found"]})
            return self.reply(202)

    return H


@pytest.fixture
def api():
    state = {"requests": [], "create_status": 202, "listed": [], "patch_404s": 0}
    server = HTTPServer(("127.0.0.1", free_port()), make_handler(state))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()


def run(api, result, **extra):
    env = {
        **os.environ,
        "DD_API_URL": api["url"],
        "DD_API_KEY": "test-api-key",
        "DD_APP_KEY": "test-app-key",
        "DORA_ENV": "replicated-unstable",
        "RESULT": result,
        "DEPLOYMENT_ID": CURRENT,
        "STARTED_AT": "1796150000",
        "FINISHED_AT": "1796150600",
        "COMMIT_SHA": "a" * 40,
        "REPOSITORY_URL": "https://github.com/OpenHands/OpenHands-Cloud",
        "VERSION": "491",
        "PATCH_INTERVAL": "0",
        **extra,
    }
    return subprocess.run([str(SCRIPT)], env=env, capture_output=True, text=True)


def deployment(dep_id, started_at, change_failure):
    return {"id": dep_id, "type": "dora_deployment",
            "attributes": {"started_at": started_at, "change_failure": change_failure}}


def patches(api):
    return [(path, body) for method, path, body in api["requests"] if method == "PATCH"]


def test_every_deploy_is_created_with_its_id_times_and_commit(api):
    assert run(api, "success").returncode == 0
    method, path, body = api["requests"][0]
    assert (method, path) == ("POST", "/api/v2/dora/deployment")
    attrs = body["data"]["attributes"]
    assert attrs["id"] == CURRENT
    assert attrs["service"] == "openhands"
    assert attrs["env"] == "replicated-unstable"
    assert attrs["version"] == "491"
    assert (attrs["started_at"], attrs["finished_at"]) == (1796150000, 1796150600)
    assert attrs["git"] == {"commit_sha": "a" * 40,
                            "repository_url": "https://github.com/OpenHands/OpenHands-Cloud"}


def test_failed_deploy_is_marked_a_change_failure_on_the_plural_path(api):
    assert run(api, "failure").returncode == 0
    assert patches(api) == [(f"/api/v2/dora/deployments/{CURRENT}", {"data": {
        "id": CURRENT, "type": "dora_deployment_patch_request",
        "attributes": {"change_failure": True}}})]


def test_failure_update_retries_while_the_new_deployment_is_not_indexed(api):
    api["patch_404s"] = 2
    assert run(api, "failure").returncode == 0
    assert len(patches(api)) == 3


def test_failure_update_gives_up_after_the_attempt_budget(api):
    api["patch_404s"] = 5
    proc = run(api, "failure", PATCH_ATTEMPTS="3")
    assert proc.returncode != 0
    assert len(patches(api)) == 3
    assert "not found after 3 attempts" in proc.stdout


def test_success_after_a_failed_deploy_links_it_as_the_remediation(api):
    api["listed"] = [
        deployment("gha-replicated-unstable-100-1", "2026-11-30T10:00:00Z", False),
        deployment("gha-replicated-unstable-150-1", "2026-11-30T12:00:00Z", True),
        deployment(CURRENT, "2026-12-01T19:13:20Z", False),
    ]
    assert run(api, "success").returncode == 0
    assert patches(api) == [("/api/v2/dora/deployments/gha-replicated-unstable-150-1", {"data": {
        "id": "gha-replicated-unstable-150-1", "type": "dora_deployment_patch_request",
        "attributes": {"change_failure": True,
                       "remediation": {"id": CURRENT, "type": "rollforward"}}}})]


def test_success_after_a_healthy_deploy_changes_nothing(api):
    api["listed"] = [
        deployment("gha-replicated-unstable-100-1", "2026-11-30T10:00:00Z", True),
        deployment("gha-replicated-unstable-150-1", "2026-11-30T12:00:00Z", False),
    ]
    assert run(api, "success").returncode == 0
    assert patches(api) == []


def test_success_lists_only_this_service_and_environment(api):
    assert run(api, "success").returncode == 0
    lists = [body for method, path, body in api["requests"]
             if (method, path) == ("POST", "/api/v2/dora/deployments")]
    assert lists[0]["data"]["attributes"]["query"] == "service:openhands env:replicated-unstable"


def test_rejected_create_fails_without_further_calls(api):
    api["create_status"] = 403
    proc = run(api, "failure")
    assert proc.returncode != 0
    assert len(api["requests"]) == 1
