"""Check the allhands realm hardening in the template and on update.

New realms take the hardened default role and built-in clients from the
template, and the config script applies the same settings to existing realms on
update. The shell tests run those functions against a local, stateful Keycloak
API double. No real credentials or external services are used.
"""

import copy
import json
import re
import shutil
import subprocess
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

CHART = Path(__file__).resolve().parents[1] / "charts" / "openhands"
REALM_TEMPLATE = CHART / "files" / "allhands-realm-github-provider.json.tmpl"
CONFIG_SCRIPT = CHART / "templates" / "keycloak-config-script.yaml"

TOKEN = "synthetic-test-token"
REALM_PATH = "/admin/realms/allhands"
DEFAULT_ROLE_ID = "default-role-id"
REALM_MANAGEMENT_ID = "realm-management-id"
COMPOSITES_PATH = f"{REALM_PATH}/roles-by-id/{DEFAULT_ROLE_ID}/composites"
IMPERSONATION = {"id": "impersonation-id", "name": "impersonation", "clientRole": True}
QUERY_USERS = {"id": "query-users-id", "name": "query-users", "clientRole": True}
ADMIN_CLIENTS = ("admin-cli", "security-admin-console")


def realm_template():
    return json.loads(REALM_TEMPLATE.read_text(encoding="utf-8"))


def test_template_default_role_grants_no_realm_management_roles():
    realm = realm_template()
    name = realm["defaultRole"]["name"]
    default_role = next(role for role in realm["roles"]["realm"] if role["name"] == name)
    assert "realm-management" not in default_role["composites"].get("client", {})


def test_template_disables_only_the_realm_admin_clients():
    enabled = {client["clientId"]: client["enabled"] for client in realm_template()["clients"]}
    assert {client_id for client_id, on in enabled.items() if not on} == set(ADMIN_CLIENTS)


@pytest.mark.parametrize(
    "function", ["harden_default_role", "disable_realm_admin_clients"]
)
def test_realm_update_path_runs_the_hardening(function):
    script = CONFIG_SCRIPT.read_text(encoding="utf-8")
    update_path = script.split("Updating allhands realm configuration", 1)[1]
    update_path = update_path.split("Updated allhands realm configuration", 1)[0]
    assert f'{function} "$KC_REALM" || exit 1' in update_path


def realm_script(tmp_path, function):
    template = CONFIG_SCRIPT.read_text(encoding="utf-8")
    functions = []
    for name in ("keycloak_get_optional", "keycloak_write", function):
        match = re.search(
            rf"(?ms)^(?P<indent> +){name}\(\) \{{\n.*?^(?P=indent)\}}",
            template,
        )
        assert match, name
        functions.append(textwrap.dedent(match.group()))
    script = (
        f"set -eu\nACCESS_TOKEN={TOKEN}\n"
        + "\n".join(functions)
        + f'\n{function} "$1"\n'
    )
    # The production script uses fixed /tmp files. Keep parallel tests isolated.
    return script.replace("/tmp/", str(tmp_path) + "/")


def client(client_id, **fields):
    return {
        "id": f"{client_id}-id",
        "clientId": client_id,
        "enabled": True,
        "publicClient": True,
        "attributes": {"pkce.code.challenge.method": "S256"},
        **fields,
    }


@pytest.fixture
def api():
    state = {
        "realm": {
            "realm": "allhands",
            "defaultRole": {"id": DEFAULT_ROLE_ID, "name": "default-roles-allhands"},
        },
        "composites": [IMPERSONATION, QUERY_USERS],
        "composites_status": 200,
        "clients": [
            client("realm-management", id=REALM_MANAGEMENT_ID, publicClient=False),
            client("account-console"),
            client("admin-cli"),
            client("security-admin-console"),
        ],
        "clients_status": 200,
        "put_status": 204,
        "deletes": [],
        "puts": [],
        "authorization": set(),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def respond(self, status, value):
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def read_body(self):
            state["authorization"].add(self.headers["Authorization"])
            return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

        def do_GET(self):
            state["authorization"].add(self.headers["Authorization"])
            url = urlsplit(self.path)
            if self.path == REALM_PATH:
                self.respond(200, state["realm"])
            elif url.path == f"{REALM_PATH}/clients":
                client_id = parse_qs(url.query)["clientId"][0]
                found = [c for c in state["clients"] if c["clientId"] == client_id]
                self.respond(state["clients_status"], found)
            elif self.path == f"{COMPOSITES_PATH}/clients/{REALM_MANAGEMENT_ID}":
                self.respond(state["composites_status"], state["composites"])
            else:
                self.respond(404, {"error": "not found"})

        def do_DELETE(self):
            body = self.read_body()
            state["deletes"].append((self.path, body))
            if self.path != COMPOSITES_PATH:
                self.respond(404, {"error": "not found"})
                return
            removed = {role["id"] for role in body}
            state["composites"] = [r for r in state["composites"] if r["id"] not in removed]
            self.send_response(204)
            self.end_headers()

        def do_PUT(self):
            body = self.read_body()
            state["puts"].append((self.path, body))
            paths = [f"{REALM_PATH}/clients/{c['id']}" for c in state["clients"]]
            if self.path not in paths:
                self.respond(404, {"error": "not found"})
            elif state["put_status"] != 204:
                self.respond(state["put_status"], {"error": "unknown_error"})
            else:
                state["clients"][paths.index(self.path)] = body
                self.send_response(204)
                self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def run(tmp_path, api, function):
    for executable in ("jq", "curl"):
        if not shutil.which(executable):
            pytest.skip(f"{executable} is required for the shell regression")
    url, _state = api
    # dash runs the script in the Keycloak config container.
    shell = shutil.which("dash") or "sh"
    return subprocess.run(
        [shell, "-c", realm_script(tmp_path, function), "sh", url + REALM_PATH],
        text=True,
        capture_output=True,
        timeout=15,
    )


def test_default_role_update_is_targeted_and_idempotent(tmp_path, api):
    _url, state = api

    first = run(tmp_path, api, "harden_default_role")
    assert first.returncode == 0, first.stdout + first.stderr
    assert "Updated the default role" in first.stdout
    assert state["deletes"] == [(COMPOSITES_PATH, [IMPERSONATION])]
    assert state["composites"] == [QUERY_USERS]

    second = run(tmp_path, api, "harden_default_role")
    assert second.returncode == 0, second.stdout + second.stderr
    assert "Updated" not in second.stdout
    assert len(state["deletes"]) == 1
    assert state["authorization"] == {f"Bearer {TOKEN}"}


def test_fails_when_composites_cannot_be_read(tmp_path, api):
    _url, state = api
    state["composites_status"] = 500

    result = run(tmp_path, api, "harden_default_role")
    assert result.returncode != 0
    assert "HTTP 500" in result.stderr
    assert state["deletes"] == []


def test_fails_without_a_default_role(tmp_path, api):
    _url, state = api
    state["realm"] = {"realm": "allhands"}

    result = run(tmp_path, api, "harden_default_role")
    assert result.returncode != 0
    assert "default role" in result.stderr
    assert state["deletes"] == []


def test_disables_only_the_admin_clients_and_is_idempotent(tmp_path, api):
    _url, state = api
    before = copy.deepcopy(state["clients"])

    first = run(tmp_path, api, "disable_realm_admin_clients")
    assert first.returncode == 0, first.stdout + first.stderr
    for client_id in ADMIN_CLIENTS:
        assert f"Disabled client: {client_id}" in first.stdout
    # Each PUT sends back the whole client, changing only "enabled".
    assert state["puts"] == [
        (f"{REALM_PATH}/clients/{c['id']}", {**c, "enabled": False})
        for c in before
        if c["clientId"] in ADMIN_CLIENTS
    ]
    assert {c["clientId"]: c["enabled"] for c in state["clients"]} == {
        "realm-management": True,
        "account-console": True,
        "admin-cli": False,
        "security-admin-console": False,
    }

    second = run(tmp_path, api, "disable_realm_admin_clients")
    assert second.returncode == 0, second.stdout + second.stderr
    assert "Disabled" not in second.stdout
    assert len(state["puts"]) == 2
    assert state["authorization"] == {f"Bearer {TOKEN}"}


def test_a_missing_admin_client_is_skipped(tmp_path, api):
    _url, state = api
    state["clients"] = [c for c in state["clients"] if c["clientId"] != "admin-cli"]

    result = run(tmp_path, api, "disable_realm_admin_clients")
    assert result.returncode == 0, result.stdout + result.stderr
    assert [path for path, _body in state["puts"]] == [
        f"{REALM_PATH}/clients/security-admin-console-id"
    ]


@pytest.mark.parametrize(
    "failure,status,message",
    [
        ("clients_status", 500, "HTTP 500"),
        ("clients_status", 404, "did not return the realm's admin-cli client"),
        ("put_status", 500, "HTTP 500"),
    ],
)
def test_fails_when_keycloak_rejects_a_client_request(
    tmp_path, api, failure, status, message
):
    _url, state = api
    state[failure] = status

    result = run(tmp_path, api, "disable_realm_admin_clients")
    assert result.returncode != 0
    assert message in result.stderr
    assert all(c["enabled"] for c in state["clients"])
