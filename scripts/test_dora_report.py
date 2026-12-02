"""Contract tests for scripts/dora_report.sh and the step that runs it.

Each script test runs the real script against a stub Datadog API on localhost,
so the assertions cover the shell's control flow and the request it sends.
"""

import json
import os
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/dora_report.sh"
DEPLOY_WORKFLOW = ROOT / ".github/workflows/deploy-replicated.yml"
UNSTABLE_WORKFLOW = ROOT / ".github/workflows/release-replicated-unstable.yml"
DEPLOYMENT_ID = "gha-replicated-unstable-200-1"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def api():
    state = {"requests": [], "status": 202}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            state["requests"].append((self.path, dict(self.headers), json.loads(self.rfile.read(n))))
            self.send_response(state["status"])
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = HTTPServer(("127.0.0.1", free_port()), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()


def run(api):
    env = {
        **os.environ,
        "DD_API_URL": api["url"],
        "DD_API_KEY": "test-api-key",
        "DORA_ENV": "replicated-unstable",
        "DEPLOYMENT_ID": DEPLOYMENT_ID,
        "STARTED_AT": "1796150000",
        "FINISHED_AT": "1796150600",
        "COMMIT_SHA": "a" * 40,
        "REPOSITORY_URL": "https://github.com/OpenHands/OpenHands-Cloud",
        "VERSION": "491",
    }
    return subprocess.run([str(SCRIPT)], env=env, capture_output=True, text=True)


def test_a_deploy_is_created_with_its_id_times_version_and_commit(api):
    assert run(api).returncode == 0
    [(path, headers, body)] = api["requests"]
    assert path == "/api/v2/dora/deployment"
    assert headers["DD-API-KEY"] == "test-api-key"
    assert body == {"data": {"attributes": {
        "id": DEPLOYMENT_ID, "service": "openhands", "env": "replicated-unstable",
        "version": "491", "started_at": 1796150000, "finished_at": 1796150600,
        "git": {"commit_sha": "a" * 40,
                "repository_url": "https://github.com/OpenHands/OpenHands-Cloud"}}}}


def test_a_rejected_create_fails_with_a_warning(api):
    api["status"] = 403
    proc = run(api)
    assert proc.returncode != 0
    assert "DORA create returned HTTP 403" in proc.stdout


def deploy_steps():
    steps = yaml.safe_load(DEPLOY_WORKFLOW.read_text())["jobs"]["deploy"]["steps"]
    return [step.get("name") for step in steps], {step.get("name"): step for step in steps}


def test_only_a_successful_deploy_is_reported_and_reporting_never_fails_the_job():
    names, steps = deploy_steps()
    step = steps["Report to DORA"]
    assert names.index("Report to DORA") > names.index("Deploy")
    assert step["if"] == "success() && inputs.dora_env != ''"
    assert step["continue-on-error"] is True
    assert step["run"] == "scripts/dora_report.sh"


def test_the_deploy_id_names_the_instance_and_the_run_attempt():
    _, steps = deploy_steps()
    assert steps["Report to DORA"]["env"]["DEPLOYMENT_ID"] == (
        "gha-replicated-${{ inputs.instance }}-${{ github.run_id }}-${{ github.run_attempt }}")


def test_unstable_release_reports_to_its_own_dora_environment():
    deploy = yaml.safe_load(UNSTABLE_WORKFLOW.read_text())["jobs"]["deploy"]
    assert deploy["with"]["dora_env"] == "replicated-unstable"
    assert deploy["secrets"]["dd_api_key"] == "${{ secrets.CD_VISIBILITY_DD_API_KEY }}"


def test_beta_release_reports_to_its_own_dora_environment():
    workflow = ROOT / ".github/workflows/release-replicated-beta.yml"
    deploy = yaml.safe_load(workflow.read_text())["jobs"]["deploy"]
    assert deploy["with"]["dora_env"] == "replicated-beta"
    assert deploy["secrets"]["dd_api_key"] == "${{ secrets.CD_VISIBILITY_DD_API_KEY }}"
