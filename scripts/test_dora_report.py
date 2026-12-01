"""Contract tests for scripts/dora_report.sh.

Each test runs the real script against a stub Datadog API on localhost, so the
assertions cover the shell's control flow and the requests it sends.
"""

import json
import os
import socket
import subprocess
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/dora_report.sh"
DEPLOY_WORKFLOW = ROOT / ".github/workflows/deploy-replicated.yml"
UNSTABLE_WORKFLOW = ROOT / ".github/workflows/release-replicated-unstable.yml"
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
            return self.reply(state["patch_status"])

    return H


@pytest.fixture
def api():
    state = {"requests": [], "create_status": 202, "listed": [], "patch_404s": 0,
             "patch_status": 202}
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


RELEASE_FAILURES = [
    "preflights failed: [...]",
    "upgrade-failed",
    "instance reported the deploy of cursor 491 (sequence 110) failed",
    "timed out waiting for cursor 491 to deploy; last state: pending",
    "timed out waiting for the app to report ready",
    "deployed but unhealthy: [...]",
    "config rejected: HTTP 400 — new release likely added a required item with no default",
    "config rejected: required config item llm_api_key is missing — new release likely added a required item with no default",
    "cursor 491 not deployable: unknown",
]
PROCESS_FAILURES = [
    "login to https://admin.example:30000 returned HTTP 503",
    "cursor 491 was deployed before and the instance has moved past it",
    "cursor 491 never became an available update for openhands",
    "start-upgrade-service rejected: <empty response>",
    "deploy rejected: HTTP 500",
    "deploy rejected: config rejected by the upstream proxy",
    "config rejected: HTTP 502 — new release likely added a required item with no default",
    "config rejected: HTTP 000 curl: (28) timed out — new release likely added a required item with no default",
    "config rejected: <empty response> — new release likely added a required item with no default",
]


def failed_run(api, tmp_path, reason, **extra):
    if reason is None:
        return run(api, "failure", FAILURE_FILE=str(tmp_path / "missing"), **extra)
    f = tmp_path / "deploy-failure"
    f.write_text(reason + "\n")
    return run(api, "failure", FAILURE_FILE=str(f), **extra)


@pytest.mark.parametrize("reason", RELEASE_FAILURES)
def test_a_rejected_release_is_marked_a_change_failure(api, tmp_path, reason):
    assert failed_run(api, tmp_path, reason).returncode == 0
    assert [path for path, _ in patches(api)] == [f"/api/v2/dora/deployments/{CURRENT}"]


@pytest.mark.parametrize("reason", PROCESS_FAILURES + [None])
def test_a_deploy_process_failure_is_recorded_but_not_a_change_failure(api, tmp_path, reason):
    assert failed_run(api, tmp_path, reason).returncode == 0
    assert [(m, p) for m, p, _ in api["requests"]] == [("POST", "/api/v2/dora/deployment")]


def test_failed_deploy_is_marked_a_change_failure_on_the_plural_path(api, tmp_path):
    assert failed_run(api, tmp_path, RELEASE_FAILURES[2]).returncode == 0
    assert patches(api) == [(f"/api/v2/dora/deployments/{CURRENT}", {"data": {
        "id": CURRENT, "type": "dora_deployment_patch_request",
        "attributes": {"change_failure": True}}})]


def test_failure_update_retries_while_the_new_deployment_is_not_indexed(api, tmp_path):
    api["patch_404s"] = 2
    assert failed_run(api, tmp_path, RELEASE_FAILURES[2]).returncode == 0
    assert len(patches(api)) == 3


def test_failure_update_gives_up_after_the_attempt_budget(api, tmp_path):
    api["patch_404s"] = 5
    proc = failed_run(api, tmp_path, RELEASE_FAILURES[2], PATCH_ATTEMPTS="3")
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


def test_rejected_create_fails_without_further_calls(api, tmp_path):
    api["create_status"] = 403
    proc = failed_run(api, tmp_path, RELEASE_FAILURES[2])
    assert proc.returncode != 0
    assert len(api["requests"]) == 1


def test_update_error_other_than_not_found_fails_without_retrying(api, tmp_path):
    api["patch_status"] = 500
    proc = failed_run(api, tmp_path, RELEASE_FAILURES[2])
    assert proc.returncode != 0
    assert len(patches(api)) == 1
    assert "returned HTTP 500" in proc.stdout


def test_a_cancelled_deploy_is_not_reported(api):
    assert run(api, "cancelled").returncode == 0
    assert api["requests"] == []


def test_previous_deploy_is_the_latest_by_start_time_not_api_order(api):
    api["listed"] = [
        deployment("gha-replicated-unstable-150-1", "2026-11-30T12:00:00Z", True),
        deployment("gha-replicated-unstable-100-1", "2026-11-30T10:00:00Z", False),
    ]
    assert run(api, "success").returncode == 0
    assert [path for path, _ in patches(api)] == [
        "/api/v2/dora/deployments/gha-replicated-unstable-150-1"]


def test_success_searches_the_30_days_before_the_deploy_finished(api):
    assert run(api, "success").returncode == 0
    body = next(body for method, path, body in api["requests"]
                if (method, path) == ("POST", "/api/v2/dora/deployments"))
    attrs = body["data"]["attributes"]

    def iso(ts):
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    assert (attrs["from"], attrs["to"]) == (iso(1796150600 - 30 * 86400), iso(1796150600))


def report_step():
    steps = yaml.safe_load(DEPLOY_WORKFLOW.read_text())["jobs"]["deploy"]["steps"]
    names = [step.get("name") for step in steps]
    return names, steps[names.index("Report to DORA")]


def test_report_step_runs_after_failed_deploys_and_never_fails_the_job():
    names, step = report_step()
    assert names.index("Report to DORA") > names.index("Deploy")
    assert step["if"] == "always() && inputs.dora_env != ''"
    assert step["continue-on-error"] is True
    assert step["env"]["RESULT"] == "${{ job.status }}"
    assert step["run"] == "scripts/dora_report.sh"
    steps = yaml.safe_load(DEPLOY_WORKFLOW.read_text())["jobs"]["deploy"]["steps"]
    deploy = steps[names.index("Deploy")]
    assert deploy["env"]["FAILURE_FILE"] == step["env"]["FAILURE_FILE"]


def test_unstable_release_reports_to_its_own_dora_environment():
    deploy = yaml.safe_load(UNSTABLE_WORKFLOW.read_text())["jobs"]["deploy"]
    assert deploy["with"]["dora_env"] == "replicated-unstable"
    assert deploy["secrets"]["dd_api_key"] == "${{ secrets.CD_VISIBILITY_DD_API_KEY }}"
    assert deploy["secrets"]["dd_app_key"] == "${{ secrets.CD_VISIBILITY_DD_APP_KEY }}"
