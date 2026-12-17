"""Opt-in real Keycloak tests: KEYCLOAK_TEST_IMAGE=quay.io/keycloak/keycloak:26.3.3."""

import json
import os
import re
import runpy
import subprocess
import tempfile
import textwrap
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP_PASSWORD = "local-bootstrap-test-password"
SCOPE_SCRIPT_FILE = Path(tempfile.gettempdir()) / "keycloak-admin-api-scope-test.sh"

# Decided from the image tag, so version-specific tests skip before a container starts.
_TAG = re.search(r":(\d+)\.(\d+)\.(\d+)", os.environ.get("KEYCLOAK_TEST_IMAGE", ""))
HAS_ADMIN_API_SCOPE = bool(_TAG) and tuple(map(int, _TAG.groups())) >= (26, 8, 2)
new_keycloak = pytest.mark.skipif(
    not HAS_ADMIN_API_SCOPE, reason="Needs Keycloak 26.8.2 or later"
)
old_keycloak = pytest.mark.skipif(
    HAS_ADMIN_API_SCOPE, reason="Needs a Keycloak before 26.8.2"
)


def request(url, data=None, token=None, method=None, json_body=None):
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if isinstance(data, dict):
        data = urllib.parse.urlencode(data).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            body = response.read()
            return response.status, json.loads(body) if body else None
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def login(url, password):
    return request(
        url + "/realms/master/protocol/openid-connect/token",
        {
            "client_id": "admin-cli",
            "grant_type": "password",
            "username": "admin",
            "password": password,
        },
    )


@pytest.fixture(autouse=True)
def _scope_script_file():
    SCOPE_SCRIPT_FILE.write_text(scope_script())


def start_keycloak(image, remove_on_exit):
    container = subprocess.check_output(
        [
            "docker",
            "run",
            "-d",
            *(["--rm"] if remove_on_exit else []),
            "-p",
            "127.0.0.1::8080",
            "-e",
            "KC_BOOTSTRAP_ADMIN_USERNAME=tmpadmin",
            "-e",
            f"KC_BOOTSTRAP_ADMIN_PASSWORD={BOOTSTRAP_PASSWORD}",
            image,
            "start-dev",
        ],
        text=True,
    ).strip()
    try:
        port = subprocess.check_output(
            ["docker", "port", container, "8080"], text=True
        ).strip()
        url = "http://" + port
        for _ in range(120):
            try:
                if request(url + "/realms/master")[0] == 200:
                    return container, url
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                pass
            time.sleep(1)
        pytest.fail("Local Keycloak did not become ready")
    except BaseException:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)
        raise


@pytest.fixture(scope="module")
def keycloak_pristine_image():
    """A Keycloak image whose database is initialised but otherwise untouched.

    Every test changes the master realm, and the first reconcile consumes the
    bootstrap admin, so tests cannot share a running Keycloak. Booting from an
    initialised database skips the slow first-start setup, so each test still
    gets a fresh Keycloak at a fraction of the cost.
    """
    image = os.environ.get("KEYCLOAK_TEST_IMAGE")
    if not image:
        pytest.skip("Set KEYCLOAK_TEST_IMAGE to run Docker integration tests")
    snapshot = f"keycloak-admin-password-test:{os.getpid()}"
    container, _ = start_keycloak(image, remove_on_exit=False)
    try:
        subprocess.run(
            ["docker", "stop", "--time", "30", container],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["docker", "commit", container, snapshot],
            check=True,
            capture_output=True,
        )
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)
    try:
        yield snapshot
    finally:
        subprocess.run(["docker", "rmi", "-f", snapshot], capture_output=True)


@pytest.fixture
def keycloak(keycloak_pristine_image):
    container, url = start_keycloak(keycloak_pristine_image, remove_on_exit=True)
    try:
        yield url
    finally:
        subprocess.run(
            ["docker", "rm", "-f", container], check=True, capture_output=True
        )


def scope_script():
    template = (ROOT / "charts/openhands/templates/_keycloak.yaml").read_text()
    return template.split('define "openhands.keycloakAdminApiScopeScript" -}}\n', 1)[
        1
    ].split("\n{{- end }}", 1)[0]


def reconcile(
    url,
    password="",
    success=True,
    client_id="",
    client_secret="",
    needs_scope=False,
    timeout=None,
    extra_env=None,
):
    template = (
        ROOT / "charts/openhands/templates/keycloak-config-script.yaml"
    ).read_text()
    script = textwrap.dedent(template.split("keycloak-config.sh: |\n", 1)[1])
    script = script.split("ERROR_MESSAGE=$(curl", 1)[0]
    script += "\nrefresh_access_token\n"
    env = dict(
        os.environ,
        KEYCLOAK_SERVER_URL=url,
        KEYCLOAK_ADMIN_PASSWORD=BOOTSTRAP_PASSWORD,
        KEYCLOAK_ADMIN_UI_PASSWORD=password,
        KEYCLOAK_ADMIN_CLIENT_ID=client_id,
        KEYCLOAK_ADMIN_CLIENT_SECRET=client_secret,
        KEYCLOAK_NEEDS_ADMIN_API_SCOPE=str(needs_scope).lower(),
        KEYCLOAK_TARGET_VERSION="26.8.2",
        KEYCLOAK_ADMIN_API_SCOPE_SCRIPT=str(SCOPE_SCRIPT_FILE),
        **(extra_env or {}),
    )
    result = subprocess.run(
        ["sh"],
        input=script,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=timeout,
    )
    if not success:
        assert result.returncode != 0
        return result
    assert result.returncode == 0, result.stdout + result.stderr
    if password:
        assert password not in result.stdout + result.stderr
    assert BOOTSTRAP_PASSWORD not in result.stdout + result.stderr


def test_existing_install_password_changes_and_restart(keycloak):
    reconcile(keycloak)
    status, auth = login(keycloak, BOOTSTRAP_PASSWORD)
    assert status == 200
    _, users_before = request(
        keycloak + "/admin/realms/master/users?username=admin&exact=true",
        token=auth["access_token"],
    )
    first = 'first + & = " quote \\ $ ` password'
    reconcile(keycloak, first)
    assert login(keycloak, first)[0] == 200
    assert login(keycloak, BOOTSTRAP_PASSWORD)[1]["error"] == "invalid_grant"
    second = "second-admin-password"
    reconcile(keycloak, second)
    assert login(keycloak, second)[0] == 200
    assert login(keycloak, first)[1]["error"] == "invalid_grant"
    _, auth = login(keycloak, second)
    assert (
        request(
            keycloak + "/admin/realms/master",
            token=auth["access_token"],
            method="PUT",
            json_body={"passwordPolicy": "passwordHistory(2)"},
        )[0]
        == 204
    )
    reconcile(keycloak, second)
    reconcile(keycloak)
    _, users_after = request(
        keycloak + "/admin/realms/master/users?username=admin&exact=true",
        token=auth["access_token"],
    )
    assert users_after[0]["id"] == users_before[0]["id"]
    assert login(keycloak, second)[0] == 200
    assert login(keycloak, BOOTSTRAP_PASSWORD)[1]["error"] == "invalid_grant"


def test_fresh_install_with_custom_password(keycloak):
    reconcile(keycloak, "fresh-admin-password")
    assert login(keycloak, "fresh-admin-password")[0] == 200
    reconcile(keycloak, "replacement-admin-password")
    assert login(keycloak, "replacement-admin-password")[0] == 200


@pytest.mark.parametrize(
    "client_id,client_secret",
    [
        ("openhands-provisioner", ""),
        ("custom provisioner & review", "separate + & secret"),
    ],
)
def test_application_service_account_exists_without_console_password(
    keycloak, client_id, client_secret
):
    reconcile(keycloak, client_id=client_id, client_secret=client_secret)
    status, auth = request(
        keycloak + "/realms/master/protocol/openid-connect/token",
        {
            "client_id": client_id,
            "grant_type": "client_credentials",
            "client_secret": client_secret or BOOTSTRAP_PASSWORD,
        },
    )
    assert status == 200
    assert (
        request(keycloak + "/admin/realms/master", token=auth["access_token"])[0] == 200
    )
    assert login(keycloak, BOOTSTRAP_PASSWORD)[0] == 200
    reconcile(keycloak, client_id=client_id, client_secret=client_secret)
    assert (
        request(keycloak + "/admin/realms/master", token=auth["access_token"])[0] == 200
    )

    if client_secret:
        reconcile(
            keycloak,
            "changed-console-password",
            client_id=client_id,
            client_secret=client_secret,
        )
        assert login(keycloak, "changed-console-password")[0] == 200
        reconcile(
            keycloak, "changed-again", client_id=client_id, client_secret=client_secret
        )
        assert login(keycloak, "changed-again")[0] == 200


def provisioner_admin_status(url):
    _, token = request(
        url + "/realms/master/protocol/openid-connect/token",
        {
            "client_id": "openhands-provisioner",
            "grant_type": "client_credentials",
            "client_secret": BOOTSTRAP_PASSWORD,
        },
    )
    return request(url + "/admin/realms/master", token=token["access_token"])[0]


CONSOLE_PASSWORD = 'console + & " password'


def provisioner_without_admin_api_scope(url, password=""):
    """Set up the provisioner without kc-admin-api, like a client created before 26.8.2."""
    reconcile(url, password, client_id="openhands-provisioner")
    _, auth = login(url, password or BOOTSTRAP_PASSWORD)
    master = url + "/admin/realms/master"
    _, scopes = request(master + "/client-scopes", token=auth["access_token"])
    scope = next((s for s in scopes if s["name"] == "kc-admin-api"), None)
    assert scope is not None
    _, clients = request(
        master + "/clients?clientId=openhands-provisioner", token=auth["access_token"]
    )
    assert (
        request(
            master
            + "/clients/"
            + clients[0]["id"]
            + "/default-client-scopes/"
            + scope["id"],
            token=auth["access_token"],
            method="DELETE",
        )[0]
        == 204
    )
    assert provisioner_admin_status(url) == 401


@new_keycloak
@pytest.mark.parametrize("password", ["", CONSOLE_PASSWORD])
def test_upgrade_adds_admin_api_scope_to_existing_provisioner(keycloak, password):
    provisioner_without_admin_api_scope(keycloak, password)
    reconcile(keycloak, password, client_id="openhands-provisioner", needs_scope=True)
    assert provisioner_admin_status(keycloak) == 200


@pytest.mark.parametrize("matching_secret", [True, False])
def test_partial_provisioner_setup_and_client_collision(keycloak, matching_secret):
    reconcile(keycloak)
    _, auth = login(keycloak, BOOTSTRAP_PASSWORD)
    # Replace only the fixture's client to simulate an incomplete/colliding setup.
    _, clients = request(
        keycloak + "/admin/realms/master/clients?clientId=openhands-provisioner",
        token=auth["access_token"],
    )
    for client in clients:
        assert (
            request(
                keycloak + "/admin/realms/master/clients/" + client["id"],
                token=auth["access_token"],
                method="DELETE",
            )[0]
            == 204
        )
    assert (
        request(
            keycloak + "/admin/realms/master/clients",
            token=auth["access_token"],
            method="POST",
            json_body={
                "clientId": "openhands-provisioner",
                "enabled": True,
                "secret": BOOTSTRAP_PASSWORD
                if matching_secret
                else "unrelated-client-secret",
                "serviceAccountsEnabled": True,
                "publicClient": False,
                "fullScopeAllowed": False,
            },
        )[0]
        == 201
    )
    reconcile(keycloak, "new-dashboard-password", success=matching_secret)
    if matching_secret:
        assert login(keycloak, "new-dashboard-password")[0] == 200
        reconcile(keycloak, "next-dashboard-password")
        assert login(keycloak, "next-dashboard-password")[0] == 200
    else:
        assert login(keycloak, BOOTSTRAP_PASSWORD)[0] == 200
        assert login(keycloak, "new-dashboard-password")[1]["error"] == "invalid_grant"


def test_console_password_is_only_passed_to_provisioning_container():
    import yaml

    rendered = subprocess.check_output(
        [
            "helm",
            "template",
            "test",
            str(ROOT / "charts/openhands"),
            "--set",
            "automation.enabled=false",
            "--set",
            "keycloak.enabled=true",
            "--set",
            "keycloak.image.tag=26.8.2-debian-12-oh1",
        ],
        text=True,
    )
    deployment = next(
        doc
        for doc in yaml.safe_load_all(rendered)
        if doc
        and doc.get("kind") == "Deployment"
        and doc["metadata"]["name"] == "openhands"
    )
    spec = deployment["spec"]["template"]["spec"]
    init = next(
        container
        for container in spec["initContainers"]
        if container["name"] == "keycloak-config"
    )
    env = next(
        item for item in init["env"] if item["name"] == "KEYCLOAK_ADMIN_UI_PASSWORD"
    )
    assert env["valueFrom"]["secretKeyRef"] == {
        "name": "keycloak-admin",
        "key": "admin-ui-password",
        "optional": True,
    }
    needs = next(
        item for item in init["env"] if item["name"] == "KEYCLOAK_NEEDS_ADMIN_API_SCOPE"
    )
    assert needs["value"] == "true"
    target = next(
        item for item in init["env"] if item["name"] == "KEYCLOAK_TARGET_VERSION"
    )
    assert target["value"] == "26.8.2"
    for container in spec["containers"]:
        assert not any(
            item["name"] == "KEYCLOAK_ADMIN_UI_PASSWORD" for item in container["env"]
        )


def test_unconfigured_install_does_not_create_or_reconcile_service_client(keycloak):
    reconcile(keycloak)
    _, auth = login(keycloak, BOOTSTRAP_PASSWORD)
    url = keycloak + "/admin/realms/master/clients"
    _, clients = request(
        url + "?clientId=openhands-provisioner", token=auth["access_token"]
    )
    assert clients == []
    assert (
        request(
            url,
            token=auth["access_token"],
            method="POST",
            json_body={
                "clientId": "openhands-provisioner",
                "enabled": True,
                "secret": "unrelated-service-secret",
                "serviceAccountsEnabled": True,
                "publicClient": False,
                "fullScopeAllowed": False,
            },
        )[0]
        == 201
    )
    reconcile(keycloak)
    assert login(keycloak, BOOTSTRAP_PASSWORD)[0] == 200
    _, clients = request(
        url + "?clientId=openhands-provisioner", token=auth["access_token"]
    )
    client_url = url + "/" + clients[0]["id"]
    _, secret = request(client_url + "/client-secret", token=auth["access_token"])
    assert secret["value"] == "unrelated-service-secret"
    _, roles = request(client_url + "/scope-mappings/realm", token=auth["access_token"])
    assert not any(role["name"] == "admin" for role in roles)


def has_admin_api_scope(url, password=""):
    _, auth = login(url, password or BOOTSTRAP_PASSWORD)
    _, scopes = request(
        url + "/admin/realms/master/client-scopes", token=auth["access_token"]
    )
    return any(s["name"] == "kc-admin-api" for s in scopes)


def run_scope_hook(
    url,
    target_version,
    password="",
    client_id="openhands-provisioner",
    mode="fix",
    timeout=60,
    success=True,
    client_secret="",
    extra_env=None,
):
    script = scope_script()
    env = dict(
        os.environ,
        KEYCLOAK_SERVER_URL=url,
        KEYCLOAK_ADMIN_PASSWORD=BOOTSTRAP_PASSWORD,
        KEYCLOAK_ADMIN_UI_PASSWORD=password,
        KEYCLOAK_ADMIN_CLIENT_ID=client_id,
        KEYCLOAK_ADMIN_CLIENT_SECRET=client_secret,
        TARGET_VERSION=target_version,
        NEEDS_ADMIN_API_SCOPE=str(
            tuple(map(int, target_version.split("."))) >= (26, 8, 2)
        ).lower(),
        MODE=mode,
        **(extra_env or {}),
    )
    try:
        result = subprocess.run(
            ["sh"],
            input=script,
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        out = error.stdout or ""
        output = "TIMEOUT\n" + (out if isinstance(out, str) else out.decode())
    else:
        output = result.stdout + result.stderr
        assert (result.returncode == 0) == success, output
    assert BOOTSTRAP_PASSWORD not in output
    if password:
        assert password not in output
    return output


@new_keycloak
@pytest.mark.parametrize(
    "password,client_id",
    [
        ("", "openhands-provisioner"),
        (CONSOLE_PASSWORD, "openhands-provisioner"),
        # A console password alone makes keycloak-config create openhands-provisioner.
        (CONSOLE_PASSWORD, ""),
    ],
)
def test_scope_hook_adds_admin_api_scope_without_app_restart(
    keycloak, password, client_id
):
    provisioner_without_admin_api_scope(keycloak, password)
    out = run_scope_hook(keycloak, "26.8.2", password, client_id)
    assert "has the kc-admin-api scope" in out
    assert provisioner_admin_status(keycloak) == 200
    assert "nothing to do" in run_scope_hook(keycloak, "26.8.2", password, client_id)


@new_keycloak
def test_scope_hook_needs_no_admin_login_when_the_provisioner_works(keycloak):
    reconcile(keycloak, CONSOLE_PASSWORD, client_id="openhands-provisioner")
    # The console password was cleared, so neither secret matches the admin user.
    out = run_scope_hook(keycloak, "26.8.2", password="")
    assert "has Admin REST API access; nothing to do" in out


@new_keycloak
def test_scope_hook_fails_clearly_when_no_admin_password_works(keycloak):
    provisioner_without_admin_api_scope(keycloak, CONSOLE_PASSWORD)
    out = run_scope_hook(keycloak, "26.8.2", password="", success=False)
    assert "Set the Keycloak Admin Password" in out
    assert provisioner_admin_status(keycloak) == 401


@old_keycloak
def test_scope_hook_is_a_no_op_before_26_8_2(keycloak):
    reconcile(keycloak, client_id="openhands-provisioner")
    assert "nothing to do" in run_scope_hook(keycloak, "26.8.0")


@old_keycloak
def test_scope_hook_waits_while_keycloak_is_older_than_the_target(keycloak):
    # Without --wait, the hook can start before the new Keycloak replaces the old one.
    reconcile(keycloak, client_id="openhands-provisioner")
    out = run_scope_hook(keycloak, "26.8.2", timeout=15)
    assert out.startswith("TIMEOUT") and "Waiting for Keycloak 26.8.2" in out


def test_scope_hook_keeps_waiting_while_keycloak_is_down():
    out = run_scope_hook("http://127.0.0.1:9", "26.8.2", timeout=10)
    assert out.startswith("TIMEOUT") and "Waiting for Keycloak 26.8.2" in out


@old_keycloak
def test_scope_hook_gives_up_when_keycloak_stays_older_than_the_target(keycloak):
    # For example, keycloak.image.digest pins an older image than keycloak.image.tag.
    reconcile(keycloak, client_id="openhands-provisioner")
    out = run_scope_hook(
        keycloak, "26.8.2", success=False, extra_env={"FIX_WAIT_SECONDS": "3"}
    )
    assert "still older than 26.8.2 after 3 seconds" in out
    assert "keycloak.image.digest" in out


@old_keycloak
def test_keycloak_config_gives_up_when_keycloak_stays_older_than_the_target(keycloak):
    reconcile(keycloak, client_id="openhands-provisioner")
    result = reconcile(
        keycloak,
        client_id="openhands-provisioner",
        needs_scope=True,
        success=False,
        timeout=30,
        extra_env={"FIX_WAIT_SECONDS": "3"},
    )
    assert "keycloak.image.digest" in result.stderr


@old_keycloak
def test_scope_hook_gives_up_when_the_old_keycloak_forbids_and_stays(keycloak):
    reconcile(keycloak, client_id="openhands-provisioner")
    remove_provisioner_admin_role(keycloak)
    out = run_scope_hook(
        keycloak, "26.8.2", success=False, extra_env={"FIX_WAIT_SECONDS": "3"}
    )
    assert "still older than 26.8.2 after 3 seconds" in out


def test_scope_hook_gives_up_when_keycloak_stays_down():
    out = run_scope_hook(
        "http://127.0.0.1:9",
        "26.8.2",
        success=False,
        extra_env={"FIX_WAIT_SECONDS": "2"},
    )
    assert "Keycloak did not answer for 2 seconds" in out


def test_fix_wait_ends_before_the_hook_deadline():
    # Otherwise Kubernetes kills the Job before the script logs why it waited.
    wait = int(re.search(r"FIX_WAIT_SECONDS:-(\d+)", scope_script()).group(1))
    job = (
        ROOT / "charts/openhands/templates/keycloak-admin-api-scope-job.yaml"
    ).read_text()
    deadline = int(re.search(r"activeDeadlineSeconds: (\d+)", job).group(1))
    assert wait + 30 <= deadline


def test_scope_hook_skips_an_install_without_a_provisioner(keycloak):
    reconcile(keycloak)
    out = run_scope_hook(keycloak, "26.8.2", client_id="")
    assert 'Client "openhands-provisioner" does not exist' in out


@old_keycloak
@pytest.mark.parametrize("password,passes", [(CONSOLE_PASSWORD, True), ("", False)])
def test_pre_upgrade_check_needs_a_working_admin_login(keycloak, password, passes):
    # Runs against the old Keycloak, before the 26.8.2 migration.
    reconcile(keycloak, CONSOLE_PASSWORD, client_id="openhands-provisioner")
    out = run_scope_hook(keycloak, "26.8.2", password, mode="check", success=passes)
    if passes:
        assert "admin login works" in out
    else:
        assert "Set a new Keycloak Admin Password" in out


def test_pre_upgrade_check_skips_upgrades_that_keep_keycloak_before_26_8_2(keycloak):
    reconcile(keycloak, CONSOLE_PASSWORD, client_id="openhands-provisioner")
    out = run_scope_hook(keycloak, "26.8.0", mode="check")
    assert "does not need the kc-admin-api scope" in out


@old_keycloak
def test_keycloak_config_waits_while_the_old_keycloak_still_serves(keycloak):
    reconcile(keycloak, client_id="openhands-provisioner")
    with pytest.raises(subprocess.TimeoutExpired) as error:
        reconcile(
            keycloak, client_id="openhands-provisioner", needs_scope=True, timeout=15
        )
    out = error.value.stdout or ""
    out = out if isinstance(out, str) else out.decode()
    assert "Waiting for Keycloak 26.8.2 to serve the admin API" in out


@old_keycloak
def test_pre_upgrade_check_applies_a_changed_console_password(keycloak):
    reconcile(keycloak, CONSOLE_PASSWORD, client_id="openhands-provisioner")
    changed = "changed console password"
    out = run_scope_hook(keycloak, "26.8.2", changed, mode="check")
    assert "admin login works" in out
    assert login(keycloak, changed)[0] == 200


@new_keycloak
@pytest.mark.parametrize("password,passes", [(CONSOLE_PASSWORD, True), ("", False)])
def test_pre_upgrade_check_after_keycloak_rejects_the_provisioner(
    keycloak, password, passes
):
    provisioner_without_admin_api_scope(keycloak, CONSOLE_PASSWORD)
    out = run_scope_hook(keycloak, "26.8.2", password, mode="check", success=passes)
    assert ("admin login works" in out) == passes
    assert ("to the current password of the Keycloak admin user" in out) != passes


def test_scope_hook_leaves_a_client_with_a_wrong_secret_alone(keycloak):
    reconcile(keycloak, client_id="openhands-provisioner")
    out = run_scope_hook(keycloak, "26.8.2", client_secret="not-the-client-secret")
    assert 'rejects the "openhands-provisioner" client secret' in out


@new_keycloak
def test_scope_hook_fails_clearly_when_the_provisioner_lacks_admin_rights(keycloak):
    reconcile(keycloak, client_id="openhands-provisioner")
    _, auth = login(keycloak, BOOTSTRAP_PASSWORD)
    master = keycloak + "/admin/realms/master"
    _, clients = request(
        master + "/clients?clientId=openhands-provisioner", token=auth["access_token"]
    )
    _, user = request(
        master + "/clients/" + clients[0]["id"] + "/service-account-user",
        token=auth["access_token"],
    )
    _, admin_role = request(master + "/roles/admin", token=auth["access_token"])
    # With the scope but without the admin role, the admin API answers 403.
    assert (
        request(
            master + "/users/" + user["id"] + "/role-mappings/realm",
            token=auth["access_token"],
            method="DELETE",
            json_body=[admin_role],
        )[0]
        == 204
    )
    out = run_scope_hook(keycloak, "26.8.2", timeout=30, success=False)
    assert "still has no Admin REST API access (provisioner: forbidden" in out


def test_keycloak_test_image_matches_the_admin_api_scope_premise(keycloak):
    reconcile(keycloak)
    assert has_admin_api_scope(keycloak) == HAS_ADMIN_API_SCOPE


def test_pre_upgrade_check_stops_the_upgrade_when_keycloak_does_not_answer():
    out = run_scope_hook(
        "http://127.0.0.1:9",
        "26.8.2",
        mode="check",
        success=False,
        extra_env={"CHECK_WAIT_SECONDS": "5"},
    )
    assert "did not answer for 5 seconds" in out


def remove_provisioner_admin_role(url):
    _, auth = login(url, BOOTSTRAP_PASSWORD)
    master = url + "/admin/realms/master"
    _, clients = request(
        master + "/clients?clientId=openhands-provisioner", token=auth["access_token"]
    )
    _, user = request(
        master + "/clients/" + clients[0]["id"] + "/service-account-user",
        token=auth["access_token"],
    )
    _, admin_role = request(master + "/roles/admin", token=auth["access_token"])
    assert (
        request(
            master + "/users/" + user["id"] + "/role-mappings/realm",
            token=auth["access_token"],
            method="DELETE",
            json_body=[admin_role],
        )[0]
        == 204
    )


@old_keycloak
def test_scope_hook_waits_for_the_scope_when_the_old_keycloak_forbids(keycloak):
    reconcile(keycloak, client_id="openhands-provisioner")
    remove_provisioner_admin_role(keycloak)
    out = run_scope_hook(keycloak, "26.8.2", timeout=15)
    assert out.startswith("TIMEOUT")
    assert "to create the kc-admin-api scope" in out


@old_keycloak
def test_pre_upgrade_check_stops_on_a_refused_console_password(keycloak):
    reconcile(keycloak, CONSOLE_PASSWORD, client_id="openhands-provisioner")
    _, auth = login(keycloak, CONSOLE_PASSWORD)
    assert (
        request(
            keycloak + "/admin/realms/master",
            token=auth["access_token"],
            method="PUT",
            json_body={"passwordPolicy": "length(40)"},
        )[0]
        == 204
    )
    out = run_scope_hook(keycloak, "26.8.2", "too short", mode="check", success=False)
    assert "Keycloak refused the console password" in out
    assert "Set a new Keycloak Admin Password" not in out


def test_scope_hook_retries_an_admin_login_that_gets_no_answer():
    # Keycloak 26.8.2 rejects the provisioner, then drops the admin login, as during a pod swap.
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            if "grant_type=client_credentials" in body:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"access_token": "provisioner"}')
            else:
                self.close_connection = True

        def do_GET(self):
            self.send_response(401)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        out = run_scope_hook(
            f"http://127.0.0.1:{server.server_port}", "26.8.2", timeout=10
        )
    finally:
        server.shutdown()
    assert out.startswith("TIMEOUT")
    assert "to create the kc-admin-api scope" in out


def stub_keycloak(token_reply, admin_reply):
    """A stand-in Keycloak. token_reply(grant) and admin_reply(path) return (status, body)."""

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, body):
            if status is None:
                self.close_connection = True
                return
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body.encode())

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            grant = "client_credentials" if "client_credentials" in body else "password"
            self._send(*token_reply(grant))

        def do_GET(self):
            self._send(*admin_reply(self.path))

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_scope_hook_retries_an_admin_login_error_that_is_not_a_rejected_password():
    server = stub_keycloak(
        lambda grant: (
            (200, '{"access_token": "provisioner"}')
            if grant == "client_credentials"
            else (500, '{"error": "unknown_error"}')
        ),
        lambda path: (401, "{}"),
    )
    try:
        out = run_scope_hook(
            f"http://127.0.0.1:{server.server_port}", "26.8.2", timeout=10
        )
    finally:
        server.shutdown()
    assert out.startswith("TIMEOUT")
    assert "to create the kc-admin-api scope" in out


def test_scope_hook_gives_up_when_the_admin_login_never_answers():
    server = stub_keycloak(
        lambda grant: (
            (200, '{"access_token": "provisioner"}')
            if grant == "client_credentials"
            else (None, "")
        ),
        lambda path: (401, "{}"),
    )
    try:
        out = run_scope_hook(
            f"http://127.0.0.1:{server.server_port}",
            "26.8.2",
            success=False,
            extra_env={"FIX_WAIT_SECONDS": "2"},
        )
    finally:
        server.shutdown()
    assert "Keycloak did not answer for 2 seconds" in out


def test_pre_upgrade_check_reports_a_missing_admin_user():
    server = stub_keycloak(
        lambda grant: (
            (200, '{"access_token": "provisioner"}')
            if grant == "client_credentials"
            else (400, '{"error": "invalid_grant"}')
        ),
        lambda path: (200, "[]") if "client-scopes" in path else (500, "{}"),
    )
    try:
        out = run_scope_hook(
            f"http://127.0.0.1:{server.server_port}",
            "26.8.2",
            CONSOLE_PASSWORD,
            mode="check",
            success=False,
        )
    finally:
        server.shutdown()
    assert "could not find the Keycloak admin user" in out


def test_pre_upgrade_check_gives_up_on_a_keycloak_that_never_answers():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            time.sleep(60)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        out = run_scope_hook(
            f"http://127.0.0.1:{server.server_port}",
            "26.8.2",
            mode="check",
            timeout=45,
            success=False,
            extra_env={"CHECK_WAIT_SECONDS": "1"},
        )
    finally:
        server.shutdown()
    assert "did not answer for 1 seconds" in out


@old_keycloak
def test_pre_upgrade_check_explains_an_admin_user_that_cannot_sign_in(keycloak):
    reconcile(keycloak, CONSOLE_PASSWORD, client_id="openhands-provisioner")
    _, auth = login(keycloak, CONSOLE_PASSWORD)
    master = keycloak + "/admin/realms/master"
    _, users = request(
        master + "/users?username=admin&exact=true", token=auth["access_token"]
    )
    assert (
        request(
            master + "/users/" + users[0]["id"],
            token=auth["access_token"],
            method="PUT",
            json_body={"requiredActions": ["CONFIGURE_TOTP"]},
        )[0]
        == 204
    )
    out = run_scope_hook(
        keycloak, "26.8.2", "another console password", mode="check", success=False
    )
    assert "may have a one-time password or a required action" in out


@old_keycloak
def test_pre_upgrade_check_passes_a_client_with_a_wrong_secret(keycloak):
    reconcile(keycloak, client_id="openhands-provisioner")
    out = run_scope_hook(
        keycloak, "26.8.2", mode="check", client_secret="not-the-client-secret"
    )
    assert "the upgrade does not change this client" in out


def test_check_wait_ends_before_the_hook_deadline():
    wait = int(re.search(r"CHECK_WAIT_SECONDS:-(\d+)", scope_script()).group(1))
    job = (
        ROOT / "charts/openhands/templates/keycloak-admin-api-scope-job.yaml"
    ).read_text()
    deadline = int(re.search(r"activeDeadlineSeconds: (\d+)", job).group(1))
    assert wait + 30 <= deadline


def test_pre_upgrade_check_does_not_blame_the_password_when_the_admin_login_gets_no_answer():
    server = stub_keycloak(
        lambda grant: (
            (200, '{"access_token": "provisioner"}')
            if grant == "client_credentials"
            else (None, "")
        ),
        lambda path: (401, "{}"),
    )
    try:
        out = run_scope_hook(
            f"http://127.0.0.1:{server.server_port}",
            "26.8.2",
            mode="check",
            success=False,
        )
    finally:
        server.shutdown()
    assert "stopped answering during the admin login check" in out
    assert "Set the Keycloak Admin Password" not in out


@pytest.mark.parametrize("legacy_grants", [False, True])
def test_laminar_client_token_permissions(keycloak, legacy_grants):
    status, auth = request(
        keycloak + "/realms/master/protocol/openid-connect/token",
        {
            "client_id": "admin-cli",
            "grant_type": "password",
            "username": "tmpadmin",
            "password": BOOTSTRAP_PASSWORD,
        },
    )
    assert status == 200
    policy = runpy.run_path(
        str(ROOT / "charts/openhands/files/reconcile-client-permissions.py")
    )
    admin = policy["Realm"](keycloak + "/admin/realms", auth["access_token"])
    admin.request("POST", "", {"realm": "client-test", "enabled": True})
    realm = policy["Realm"](admin.url + "/client-test", admin.token)
    callback = "https://custom.example.org/api/auth/callback/keycloak"
    app_callback = "https://app.example.org/oauth/callback"
    realm.request(
        "POST",
        "/clients",
        {
            "clientId": "app",
            "enabled": True,
            "protocol": "openid-connect",
            "publicClient": False,
            "secret": "test-app",
            "redirectUris": [app_callback, callback],
            "fullScopeAllowed": True,
        },
    )
    realm.request("POST", "/users", {"username": "tester", "enabled": True})
    user_id = realm.request("GET", "/users?username=tester")[0]["id"]
    if legacy_grants:
        default_role = realm.request("GET", "")["defaultRole"]["id"]
        for client, name in (
            ("broker", "read-token"),
            ("realm-management", "impersonation"),
        ):
            client_id = realm.client(client)["id"]
            role = realm.request("GET", f"/clients/{client_id}/roles/{name}")
            realm.request("POST", f"/roles-by-id/{default_role}/composites", [role])
            realm.request(
                "POST", f"/users/{user_id}/role-mappings/clients/{client_id}", [role]
            )

    for _ in range(2):
        policy["reconcile"](
            realm, "app", "app.example.org", "custom.example.org", "test-analytics"
        )
    for name, redirect, secret in (
        ("app", app_callback, "test-app"),
        ("laminar", callback, "test-analytics"),
    ):
        client = realm.client(name)
        path = "/clients/" + client["id"]
        assert client["redirectUris"] == [redirect]
        assert realm.request("GET", path + "/client-secret")["value"] == secret
        claims = realm.request(
            "GET",
            path + "/evaluate-scopes/generate-example-access-token?userId=" + user_id,
        )
        roles = claims.get("resource_access", {})
        assert ("read-token" in roles.get("broker", {}).get("roles", [])) == (
            name == "app"
        )
        assert "impersonation" not in roles.get("realm-management", {}).get("roles", [])


def run_realm_function(function, realm_url, token, tmp_path):
    template = (
        ROOT / "charts/openhands/templates/keycloak-config-script.yaml"
    ).read_text()
    functions = []
    for name in ("keycloak_get_optional", "keycloak_write", function):
        match = re.search(
            rf"(?ms)^(?P<indent> +){name}\(\) \{{\n.*?^(?P=indent)\}}", template
        )
        assert match, name
        functions.append(textwrap.dedent(match.group()))
    script = (
        "set -eu\n" + "\n".join(functions) + f'\n{function} "$1"\n'
    ).replace("/tmp/", str(tmp_path) + "/")
    result = subprocess.run(
        ["sh", "-c", script, "sh", realm_url],
        env=dict(os.environ, ACCESS_TOKEN=token),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_update_hardens_the_default_role(keycloak, tmp_path):
    reconcile(keycloak)
    token = login(keycloak, BOOTSTRAP_PASSWORD)[1]["access_token"]
    realm_url = keycloak + "/admin/realms/allhands"
    created = request(
        keycloak + "/admin/realms",
        token=token,
        json_body={"realm": "allhands", "enabled": True},
    )
    assert created[0] == 201
    default_role_id = request(realm_url, token=token)[1]["defaultRole"]["id"]
    management_id = request(
        realm_url + "/clients?clientId=realm-management", token=token
    )[1][0]["id"]
    management_roles = f"{realm_url}/clients/{management_id}/roles"
    composites = f"{realm_url}/roles-by-id/{default_role_id}/composites"

    def names(url):
        return {role["name"] for role in request(url, token=token)[1]}

    # Realms created from older templates carry this composite in the default role.
    impersonation = request(management_roles + "/impersonation", token=token)[1]
    assert request(composites, token=token, json_body=[impersonation])[0] == 204
    assert names(f"{composites}/clients/{management_id}") == {"impersonation"}

    first = run_realm_function("harden_default_role", realm_url, token, tmp_path)
    assert "Updated the default role" in first
    assert names(f"{composites}/clients/{management_id}") == set()
    second = run_realm_function("harden_default_role", realm_url, token, tmp_path)
    assert "Updated" not in second

    assert {"offline_access", "uma_authorization"} <= names(f"{composites}/realm")
    assert "impersonation" in names(management_roles + "/realm-admin/composites")


def test_admin_clients_are_disabled_on_new_and_existing_realms(keycloak, tmp_path):
    reconcile(keycloak)
    token = login(keycloak, BOOTSTRAP_PASSWORD)[1]["access_token"]
    admin_clients = ("admin-cli", "security-admin-console")

    def create_realm(realm):
        return request(keycloak + "/admin/realms", token=token, json_body=realm)[0]

    def enabled(realm, client_id):
        url = f"{keycloak}/admin/realms/{realm}/clients?clientId={client_id}"
        return [client["enabled"] for client in request(url, token=token)[1]]

    # New realms take both clients from the template, already disabled.
    template = (
        ROOT / "charts/openhands/files/allhands-realm-github-provider.json.tmpl"
    ).read_text()
    clients = [c for c in json.loads(template)["clients"] if c["clientId"] in admin_clients]
    fresh = json.dumps({"realm": "fresh", "enabled": True, "clients": clients})
    assert create_realm(json.loads(fresh.replace("$KEYCLOAK_REALM_NAME", "fresh"))) == 201
    assert [enabled("fresh", c) for c in admin_clients] == [[False], [False]]

    # Realms created from older templates have both enabled.
    assert create_realm({"realm": "allhands", "enabled": True}) == 201
    realm_url = keycloak + "/admin/realms/allhands"
    assert [enabled("allhands", c) for c in admin_clients] == [[True], [True]]

    first = run_realm_function("disable_realm_admin_clients", realm_url, token, tmp_path)
    for client_id in admin_clients:
        assert f"Disabled client: {client_id}" in first
    assert [enabled("allhands", c) for c in admin_clients] == [[False], [False]]
    assert enabled("allhands", "account-console") == [True]
    second = run_realm_function("disable_realm_admin_clients", realm_url, token, tmp_path)
    assert "Disabled" not in second

    # Admins sign in through the master realm, which keeps its own clients.
    assert login(keycloak, BOOTSTRAP_PASSWORD)[0] == 200
