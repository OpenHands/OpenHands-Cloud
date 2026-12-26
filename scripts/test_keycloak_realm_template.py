"""Tests for Keycloak realm chart invariants."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
REALM_TEMPLATE = (
    REPO_ROOT
    / "charts"
    / "openhands"
    / "files"
    / "allhands-realm-github-provider.json.tmpl"
)
KEYCLOAK_CONFIG_SCRIPT = (
    REPO_ROOT / "charts" / "openhands" / "templates" / "keycloak-config-script.yaml"
)
OPENHANDS_CHART = REPO_ROOT / "charts" / "openhands"
OPENHANDS_VALUES = OPENHANDS_CHART / "values.yaml"
OPENHANDS_VALUES_SCHEMA = OPENHANDS_CHART / "values.schema.json"
REPLICATED_OPENHANDS = REPO_ROOT / "replicated" / "openhands.yaml"


def pkce_enabled_providers_missing_method(realm: dict) -> list[str]:
    missing_pkce_method = []
    for provider in realm.get("identityProviders", []):
        config = provider.get("config") or {}
        if config.get("pkceEnabled") == "true" and not config.get("pkceMethod"):
            missing_pkce_method.append(provider.get("alias", "<unknown>"))
    return missing_pkce_method


def shell_function_body(script_template: str, function_name: str) -> str:
    match = re.search(
        rf"(?ms)^(?P<indent>[ \t]*){re.escape(function_name)}\(\) \{{\n"
        r"(?P<body>.*?)^(?P=indent)\}",
        script_template,
    )
    assert match, f"Could not find {function_name}() in keycloak-config-script.yaml"
    return match.group("body")


def keycloak_api_call_body(script_template: str) -> str:
    return shell_function_body(script_template, "keycloak_api_call")


def assert_pkce_enabled_providers_set_method(realm: dict) -> None:
    missing_pkce_method = pkce_enabled_providers_missing_method(realm)
    assert not missing_pkce_method, (
        "Identity providers with pkceEnabled=true must set pkceMethod: "
        + ", ".join(missing_pkce_method)
    )


def assert_keycloak_api_call_detects_error_message(script_template: str) -> None:
    body = keycloak_api_call_body(script_template)
    assert "errorMessage" in body, (
        "keycloak_api_call() must treat Keycloak errorMessage responses as errors"
    )


def test_realm_template_is_valid_json() -> None:
    json.loads(REALM_TEMPLATE.read_text(encoding="utf-8"))


def test_realm_template_allows_auth_flow_email_verification_redirect() -> None:
    realm = json.loads(REALM_TEMPLATE.read_text(encoding="utf-8"))
    client = next(
        client
        for client in realm["clients"]
        if client["clientId"] == "$KEYCLOAK_CLIENT_ID"
    )

    assert (
        "https://$WEB_HOST/login?email_verified=true" in client["redirectUris"]
    )


def test_pkce_enabled_identity_providers_set_pkce_method() -> None:
    realm = json.loads(REALM_TEMPLATE.read_text(encoding="utf-8"))
    assert_pkce_enabled_providers_set_method(realm)


def test_pkce_guard_catches_missing_method() -> None:
    realm = {
        "identityProviders": [
            {
                "alias": "azure_devops",
                "config": {"pkceEnabled": "true"},
            },
            {
                "alias": "github",
                "config": {"pkceEnabled": "false"},
            },
        ],
    }

    with pytest.raises(AssertionError, match="azure_devops"):
        assert_pkce_enabled_providers_set_method(realm)


def test_keycloak_api_call_checks_error_message_responses() -> None:
    script_template = KEYCLOAK_CONFIG_SCRIPT.read_text(encoding="utf-8")
    assert_keycloak_api_call_detects_error_message(script_template)


def test_keycloak_api_call_extraction_is_not_tied_to_yaml_indent() -> None:
    script_template = """\
  keycloak_api_call() {
    ERROR=$(echo "$RESPONSE" | jq -r '.errorMessage')
  }
"""

    assert "errorMessage" in keycloak_api_call_body(script_template)


def test_keycloak_api_call_propagates_transport_failure() -> None:
    if shutil.which("jq") is None:
        pytest.skip("jq not available")

    script_template = KEYCLOAK_CONFIG_SCRIPT.read_text(encoding="utf-8")
    helper = keycloak_api_call_body(script_template)
    result = subprocess.run(
        [
            "sh",
            "-c",
            f"keycloak_api_call() {{\n{helper}}}\nkeycloak_api_call false",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0


def test_keycloak_write_checks_empty_response_http_status(tmp_path: Path) -> None:
    class StatusHandler(BaseHTTPRequestHandler):
        status = 204

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(self.status)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    script_template = KEYCLOAK_CONFIG_SCRIPT.read_text(encoding="utf-8")
    helper = shell_function_body(script_template, "keycloak_write")
    command = f"keycloak_write() {{\n{helper}}}\nACCESS_TOKEN=test keycloak_write POST \"$1\" \"$2\""
    payload = tmp_path / "payload.json"
    payload.write_text("{}", encoding="utf-8")

    server = ThreadingHTTPServer(("127.0.0.1", 0), StatusHandler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/resource"

    try:
        success = subprocess.run(
            ["sh", "-c", command, "sh", url, str(payload)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert success.returncode == 0

        StatusHandler.status = 403
        failure = subprocess.run(
            ["sh", "-c", command, "sh", url, str(payload)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert failure.returncode != 0
        assert "HTTP 403" in failure.stderr
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_enterprise_sso_writes_use_status_checked_helper() -> None:
    script = KEYCLOAK_CONFIG_SCRIPT.read_text(encoding="utf-8")

    provider_path = '"$KC_REALM/identity-provider/instances/enterprise_sso'
    instances_path = '"$KC_REALM/identity-provider/instances'
    assert script.count(f"keycloak_write PUT {provider_path}") == 4
    assert script.count(f"keycloak_write POST {instances_path}") == 3
    assert not re.search(
        r'keycloak_api_call "curl -s -X (?:POST|PUT) [^\n]*enterprise_sso',
        script,
    )


def sso_session_jq_filter(script_template: str) -> str:
    match = re.search(
        r"jq --argjson idle \"\$SSO_SESSION_IDLE_TIMEOUT\" "
        r"--argjson max \"\$SSO_SESSION_MAX_LIFESPAN\" \\\n"
        r"\s*'([^']+)'",
        script_template,
    )
    assert match, (
        "Could not find the SSO session lifetime jq override in "
        "keycloak-config-script.yaml"
    )
    return match.group(1)


def test_keycloak_config_script_applies_sso_session_lifetimes() -> None:
    """The config script must apply keycloak.ssoSession* values to the realm JSON.

    The realm template itself must stay valid JSON, so the numeric session
    lifetimes are applied with jq after envsubst rather than templated in.
    """
    script_template = KEYCLOAK_CONFIG_SCRIPT.read_text(encoding="utf-8")

    assert ".Values.keycloak.ssoSessionIdleTimeout" in script_template
    assert ".Values.keycloak.ssoSessionMaxLifespan" in script_template

    jq_filter = sso_session_jq_filter(script_template)
    assert ".ssoSessionIdleTimeout = $idle" in jq_filter
    assert ".ssoSessionMaxLifespan = $max" in jq_filter


def test_sso_session_jq_filter_rewrites_realm_lifetimes() -> None:
    """Run the script's actual jq filter against the realm template."""
    if shutil.which("jq") is None:
        pytest.skip("jq not available")

    script_template = KEYCLOAK_CONFIG_SCRIPT.read_text(encoding="utf-8")
    jq_filter = sso_session_jq_filter(script_template)

    result = subprocess.run(
        [
            "jq",
            "--argjson",
            "idle",
            "28800",
            "--argjson",
            "max",
            "2592000",
            jq_filter,
            str(REALM_TEMPLATE),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    realm = json.loads(result.stdout)
    assert realm["ssoSessionIdleTimeout"] == 28800
    assert realm["ssoSessionMaxLifespan"] == 2592000


EVENT_SETTINGS = (
    "eventsEnabled",
    "eventsExpiration",
    "eventsListeners",
    "enabledEventTypes",
    "adminEventsEnabled",
    "adminEventsDetailsEnabled",
)


def test_new_realms_save_failed_logins_for_a_week() -> None:
    """The Audit Log reads the failed sign-ins from the events Keycloak saves."""
    realm = json.loads(REALM_TEMPLATE.read_text(encoding="utf-8"))

    assert realm["eventsEnabled"] is True
    assert realm["enabledEventTypes"] == ["LOGIN_ERROR"]
    assert realm["eventsExpiration"] == 7 * 24 * 60 * 60


@pytest.fixture
def keycloak_realm():
    """A Keycloak that serves one realm and applies the settings it is sent."""
    realm = SimpleNamespace(settings={}, read_status=200, updates=[])

    class RealmHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps(realm.settings).encode()
            self.send_response(realm.read_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_PUT(self) -> None:
            update = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            realm.updates.append(update)
            realm.settings.update(update)
            self.send_response(204)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), RealmHandler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    realm.url = f"http://127.0.0.1:{server.server_port}/admin/realms/allhands"
    try:
        yield realm
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def update_realm_settings(tmp_path: Path, keycloak_realm: SimpleNamespace) -> dict:
    """Run the config script's realm settings update and return what it sends."""
    for executable in ("jq", "curl"):
        if shutil.which(executable) is None:
            pytest.skip(f"{executable} not available")

    script_template = KEYCLOAK_CONFIG_SCRIPT.read_text(encoding="utf-8")
    helpers = "".join(
        f"{name}() {{\n{shell_function_body(script_template, name)}}}\n"
        for name in ("keycloak_api_call", "keycloak_get_optional")
    )
    update = re.search(
        r"(?ms)^ *# 1\. Update realm-level settings only.*?"
        r'echo "  Updated realm settings\."\n',
        script_template,
    )
    assert update, (
        "Could not find the realm settings update in keycloak-config-script.yaml"
    )
    script = (
        "set -e\n"
        "ACCESS_TOKEN=test\n"
        f"{helpers}"
        "KC_REALM=$1\n"
        "REALM_JSON=$2\n"
        'AUTH="-H \\"Authorization: Bearer $ACCESS_TOKEN\\""\n'
        'CT="-H \\"Content-Type: application/json\\""\n'
        f"{update.group()}"
    )
    sent_before = len(keycloak_realm.updates)

    result = subprocess.run(
        [
            "sh",
            "-c",
            # The script uses fixed /tmp files. Keep parallel tests apart.
            script.replace("/tmp/", f"{tmp_path}/"),
            "sh",
            keycloak_realm.url,
            str(REALM_TEMPLATE),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(keycloak_realm.updates) == sent_before + 1
    return keycloak_realm.updates[-1]


def event_settings(update: dict) -> dict:
    return {name: update[name] for name in EVENT_SETTINGS if name in update}


def test_realm_update_turns_on_saved_failed_logins_once(
    tmp_path: Path, keycloak_realm: SimpleNamespace
) -> None:
    # Arrange: a realm from an earlier chart, which never saved events.
    keycloak_realm.settings = {
        "realm": "allhands",
        "eventsEnabled": False,
        "eventsListeners": ["jboss-logging"],
        "enabledEventTypes": [],
        "adminEventsEnabled": False,
        "adminEventsDetailsEnabled": False,
    }

    # Act
    first = update_realm_settings(tmp_path, keycloak_realm)
    second = update_realm_settings(tmp_path, keycloak_realm)

    # Assert: the next update leaves the settings to the admin.
    assert event_settings(first) == {
        "eventsEnabled": True,
        "enabledEventTypes": ["LOGIN_ERROR"],
        "eventsExpiration": 604800,
    }
    assert event_settings(second) == {}


@pytest.mark.parametrize(
    "chosen",
    [
        {
            "eventsEnabled": True,
            "enabledEventTypes": ["LOGIN", "LOGIN_ERROR"],
            "eventsExpiration": 2592000,
            "adminEventsEnabled": True,
        },
        {
            "eventsEnabled": False,
            "enabledEventTypes": ["LOGIN_ERROR"],
            "eventsExpiration": 604800,
        },
        {"eventsEnabled": False, "enabledEventTypes": [], "eventsExpiration": 86400},
    ],
    ids=["saved events on", "saved events off again", "only an expiration"],
)
def test_realm_update_keeps_the_event_settings_an_admin_chose(
    tmp_path: Path, keycloak_realm: SimpleNamespace, chosen: dict
) -> None:
    # Arrange
    keycloak_realm.settings = {"realm": "allhands", **chosen}

    # Act
    update = update_realm_settings(tmp_path, keycloak_realm)

    # Assert
    assert event_settings(update) == {}


def test_realm_update_sends_no_event_settings_for_a_realm_it_cannot_read(
    tmp_path: Path, keycloak_realm: SimpleNamespace
) -> None:
    # Arrange
    keycloak_realm.read_status = 500

    # Act
    update = update_realm_settings(tmp_path, keycloak_realm)

    # Assert
    assert event_settings(update) == {}


def test_keycloak_error_guard_catches_missing_error_message() -> None:
    script_template = """\
    keycloak_api_call() {
      COMMAND=$1
      export RESPONSE=$(eval $COMMAND)
      ERROR=$(echo "$RESPONSE" | jq -r '.error')
      if [ -n "$ERROR" ] && [ "null" != "$ERROR" ]; then
        exit 1
      fi
    }
"""

    with pytest.raises(AssertionError, match="errorMessage"):
        assert_keycloak_api_call_detects_error_message(script_template)


def test_application_client_and_default_realm_roles() -> None:
    realm = json.loads(REALM_TEMPLATE.read_text())
    app = next(c for c in realm["clients"] if c["clientId"] == "$KEYCLOAK_CLIENT_ID")
    assert not app["fullScopeAllowed"]
    assert all("/api/auth/callback/keycloak" not in uri for uri in app["redirectUris"])
    default = next(
        r for r in realm["roles"]["realm"] if r["name"] == realm["defaultRole"]["name"]
    )
    grants = default["composites"]["client"]
    assert "read-token" not in grants.get("broker", [])
    assert "impersonation" not in grants.get("realm-management", [])
    assert not any(
        p.get("addReadTokenRoleOnCreate") for p in realm["identityProviders"]
    )


def test_keycloak_identity_provider_socket_timeout() -> None:
    result = subprocess.run(
        [
            "helm",
            "template",
            "test",
            str(OPENHANDS_CHART),
            "--set",
            "automation.enabled=false",
            "--set",
            "enabled=true",
            "--set",
            "keycloak.enabled=true",
        ],
        capture_output=True,
        text=True,
        check=True,
    )

    assert re.search(
        r"name: KC_SPI_CONNECTIONS_HTTP_CLIENT__DEFAULT__SOCKET_TIMEOUT_MILLIS"
        r"\s+value: [\"']15000[\"']",
        result.stdout,
    )


def test_replicated_keycloak_identity_provider_socket_timeout() -> None:
    replicated_values = REPLICATED_OPENHANDS.read_text(encoding="utf-8")

    assert re.search(
        r"name: KC_SPI_CONNECTIONS_HTTP_CLIENT__DEFAULT__SOCKET_TIMEOUT_MILLIS"
        r"\s+value: [\"']15000[\"']",
        replicated_values,
    )


def enterprise_sso_idp_jq_filter(script_template: str) -> str:
    match = re.search(
        r'jq \\\n'
        r'\s*--arg display "\$ENTERPRISE_SSO_DISPLAY_NAME" \\\n'
        r"\s*'(?P<filter>\{.*?\})' > /tmp/idp-enterprise-sso\.json",
        script_template,
        re.DOTALL,
    )
    assert match, "Could not find the enterprise SSO identity provider jq filter"
    return match.group("filter")


def enterprise_sso_import_guard(script_template: str) -> str:
    match = re.search(
        r'jq -e \\\n'
        r"\s*'(?P<filter>[^']+)' \\\n",
        script_template,
    )
    assert match, "Could not find the enterprise SSO import response guard"
    return match.group("filter")


def test_enterprise_sso_uses_one_canonical_values_key() -> None:
    values = OPENHANDS_VALUES.read_text(encoding="utf-8")
    schema = json.loads(OPENHANDS_VALUES_SCHEMA.read_text(encoding="utf-8"))
    replicated = REPLICATED_OPENHANDS.read_text(encoding="utf-8")

    assert "enterpriseSso:" not in values
    assert re.search(r"^enterpriseSSO:$", values, re.MULTILINE)
    assert "enterpriseSso" not in schema["properties"]
    assert set(schema["properties"]["enterpriseSSO"]["properties"]) == {
        "enabled",
        "displayName",
        "idpMetadataUrl",
    }
    assert "enterpriseSso:" not in replicated
    assert "    enterpriseSSO:" in replicated


def test_enterprise_sso_metadata_url_requires_https() -> None:
    schema = json.loads(OPENHANDS_VALUES_SCHEMA.read_text(encoding="utf-8"))
    metadata_schema = schema["properties"]["enterpriseSSO"]["properties"][
        "idpMetadataUrl"
    ]
    assert metadata_schema["pattern"] == r"^$|^https://[^\s]+$"


def test_enterprise_sso_uses_keycloak_import_contract() -> None:
    script = KEYCLOAK_CONFIG_SCRIPT.read_text(encoding="utf-8")

    assert re.search(
        r'identity-provider/import-config".*?Content-Type: application/json',
        script,
        re.DOTALL,
    )
    import_call = script.split('identity-provider/import-config"', 1)[1].split("|| exit 1", 1)[0]
    assert "--data-urlencode" not in import_call
    assert 'providerId: "saml"' in script
    assert "fromUrl: $from_url" in script
    assert 'has("idpEntityId")' in script
    assert 'has("singleSignOnServiceUrl")' in script
    assert 'has("signingCertificate")' in script
    assert '"validateSignature": "true"' in script
    assert 'syncMode: "FORCE"' in script


def test_enterprise_sso_import_guard_requires_signing_certificate() -> None:
    if shutil.which("jq") is None:
        pytest.skip("jq not available")

    script = KEYCLOAK_CONFIG_SCRIPT.read_text(encoding="utf-8")
    jq_filter = enterprise_sso_import_guard(script)
    imported_config = {
        "idpEntityId": "https://idp.example.com/entity",
        "singleSignOnServiceUrl": "https://idp.example.com/sso",
    }

    missing_certificate = subprocess.run(
        ["jq", "-e", jq_filter],
        input=json.dumps(imported_config),
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_certificate.returncode == 1

    imported_config["signingCertificate"] = "certificate-data"
    with_certificate = subprocess.run(
        ["jq", "-e", jq_filter],
        input=json.dumps(imported_config),
        capture_output=True,
        text=True,
        check=False,
    )
    assert with_certificate.returncode == 0


def test_enterprise_sso_jq_filter_builds_keycloak_idp() -> None:
    if shutil.which("jq") is None:
        pytest.skip("jq not available")

    script = KEYCLOAK_CONFIG_SCRIPT.read_text(encoding="utf-8")
    jq_filter = enterprise_sso_idp_jq_filter(script)
    imported_config = {
        "idpEntityId": "https://idp.example.com/entity",
        "singleSignOnServiceUrl": "https://idp.example.com/sso",
        "signingCertificate": "certificate-data",
    }
    display_name = 'Company "Platform" $(touch /tmp/should-not-run)'

    result = subprocess.run(
        ["jq", "--arg", "display", display_name, jq_filter],
        input=json.dumps(imported_config),
        capture_output=True,
        text=True,
        check=True,
    )
    identity_provider = json.loads(result.stdout)

    assert identity_provider["alias"] == "enterprise_sso"
    assert identity_provider["displayName"] == display_name
    assert identity_provider["config"]["idpEntityId"] == imported_config["idpEntityId"]
    assert identity_provider["config"]["validateSignature"] == "true"
    assert identity_provider["config"]["syncMode"] == "IMPORT"


def test_enterprise_sso_inputs_are_environment_data() -> None:
    deployment = (OPENHANDS_CHART / "templates" / "deployment.yaml").read_text(
        encoding="utf-8"
    )
    script = KEYCLOAK_CONFIG_SCRIPT.read_text(encoding="utf-8")
    replicated = REPLICATED_OPENHANDS.read_text(encoding="utf-8")

    assert "- name: ENTERPRISE_SSO_DISPLAY_NAME" in deployment
    assert "value: {{ .Values.enterpriseSSO.displayName | quote }}" in deployment
    assert "- name: ENTERPRISE_SSO_IDP_METADATA_URL" in deployment
    assert "value: {{ .Values.enterpriseSSO.idpMetadataUrl | quote }}" in deployment
    assert "{{ .Values.enterpriseSSO.displayName" not in script
    assert "{{ .Values.enterpriseSSO.idpMetadataUrl" not in script
    assert '--arg display "$ENTERPRISE_SSO_DISPLAY_NAME"' in script
    assert '--arg from_url "$ENTERPRISE_SSO_IDP_METADATA_URL"' in script
    assert (
        'displayName: repl{{ ConfigOption "enterprise_sso_display_name" | mustToJson }}'
        in replicated
    )
    assert (
        'idpMetadataUrl: repl{{ ConfigOption "enterprise_sso_idp_metadata_url" | mustToJson }}'
        in replicated
    )


def test_enterprise_sso_env_overrides_render_once_for_keycloak_init() -> None:
    display_name = "Operator SSO"
    metadata_url = "https://operator.example.com/saml/metadata"
    result = subprocess.run(
        [
            "helm",
            "template",
            "test",
            str(OPENHANDS_CHART),
            "--set",
            "automation.enabled=false",
            "--show-only",
            "templates/deployment.yaml",
            "--set",
            "enabled=true",
            "--set",
            "keycloak.enabled=true",
            "--set",
            "databaseMigrations.waitForDatabase=false",
            "--set",
            "databaseMigrations.createDatabases=false",
            "--set",
            "databaseMigrations.migrate=false",
            "--set",
            "enterpriseSSO.enabled=true",
            "--set-string",
            "enterpriseSSO.idpMetadataUrl=https://idp.example.com/saml/metadata",
            "--set-string",
            f"env.ENTERPRISE_SSO_DISPLAY_NAME={display_name}",
            "--set-string",
            f"env.ENTERPRISE_SSO_IDP_METADATA_URL={metadata_url}",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    keycloak_init = re.search(
        r"(?ms)^      - name: keycloak-config\n(?P<body>.*?)(?=^      - name: litellm-config\n)",
        result.stdout,
    )
    assert keycloak_init, "Could not find the rendered keycloak-config init container"
    rendered = keycloak_init.group("body")

    assert rendered.count("name: ENTERPRISE_SSO_DISPLAY_NAME") == 1
    assert re.search(
        rf"name: ENTERPRISE_SSO_DISPLAY_NAME\s+value: {re.escape(display_name)}",
        rendered,
    )
    assert rendered.count("name: ENTERPRISE_SSO_IDP_METADATA_URL") == 1
    assert re.search(
        rf"name: ENTERPRISE_SSO_IDP_METADATA_URL\s+value: {re.escape(metadata_url)}",
        rendered,
    )


def test_enterprise_sso_disable_path_reconciles_managed_provider() -> None:
    script = KEYCLOAK_CONFIG_SCRIPT.read_text(encoding="utf-8")

    assert '"openhandsManaged": "true"' in script
    assert "else if .Values.enterpriseSSO.idpMetadataUrl" not in script
    assert '.config.openhandsManaged == "true"' in script
    assert "jq '.enabled = false'" in script
    assert "Disabled managed identity provider: enterprise_sso" in script
