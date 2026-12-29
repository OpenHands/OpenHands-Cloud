"""Reconcile just the OIDC clients and role grants owned by the OpenHands chart."""

import json
import os
import sys
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


class Realm:
    def __init__(self, url, token):
        self.url = url
        self.token = token

    def request(self, method, path, value=None, *, allow_conflict=False):
        req = Request(
            self.url + path,
            method=method,
            headers={
                "Authorization": "Bearer " + self.token,
                "Content-Type": "application/json",
            },
            data=json.dumps(value).encode() if value is not None else None,
        )
        try:
            with urlopen(req, timeout=30) as response:
                body = response.read()
        except HTTPError as error:
            if allow_conflict and error.code == 409:
                return None
            # A client representation can contain a secret. Log only the operation.
            raise RuntimeError(
                f"Keycloak {method} {path.split('?')[0]} returned {error.code}"
            ) from None
        return json.loads(body) if body else None

    def client(self, name):
        matches = self.request("GET", "/clients?" + urlencode({"clientId": name}))
        return next((c for c in matches if c["clientId"] == name), None)


def reconcile(realm, app_name, web_host, laminar_host, secret):
    if app_name == "laminar":
        raise ValueError("OpenHands and Laminar require distinct client IDs")
    app = realm.client(app_name)
    if not app:
        raise ValueError("OpenHands client is missing")
    analytics_hosts = {laminar_host, "analytics." + web_host}
    callbacks = {
        "https://" + h + "/api/auth/callback/keycloak" for h in analytics_hosts
    }
    origins = {"https://" + h for h in analytics_hosts}
    app_path = "/clients/" + app["id"]

    # Preserve provider-token retrieval for OpenHands users, including those
    # who only inherited the old default grant. The mapper belongs to this client.
    mapper_name = "openhands-linked-provider-access"
    mapper = {
        "name": mapper_name,
        "protocol": "openid-connect",
        "protocolMapper": "oidc-hardcoded-role-mapper",
        "config": {"role": "broker.read-token"},
    }
    mappers = app_path + "/protocol-mappers/models"
    current = next(
        (m for m in realm.request("GET", mappers) if m["name"] == mapper_name), None
    )
    if current is None:
        realm.request("POST", mappers, mapper, allow_conflict=True)
        current = next(
            m for m in realm.request("GET", mappers) if m["name"] == mapper_name
        )
    if any(current.get(k) != v for k, v in mapper.items()):
        realm.request(
            "PUT", mappers + "/" + current["id"], dict(mapper, id=current["id"])
        )

    if secret:
        client = realm.client("laminar")
        settings = {
            "clientId": "laminar",
            "protocol": "openid-connect",
            "enabled": True,
            "publicClient": False,
            "clientAuthenticatorType": "client-secret",
            "secret": secret,
            "standardFlowEnabled": True,
            "directAccessGrantsEnabled": False,
            "implicitFlowEnabled": False,
            "serviceAccountsEnabled": False,
            "fullScopeAllowed": False,
            "redirectUris": ["https://" + laminar_host + "/api/auth/callback/keycloak"],
            "webOrigins": [],
            "defaultClientScopes": ["basic", "email", "profile"],
            "optionalClientScopes": [],
            "attributes": {"openhands.managed": "laminar-oidc"},
        }
        if not client:
            realm.request("POST", "/clients", settings, allow_conflict=True)
            client = realm.client("laminar")
        if (
            not client
            or (client.get("attributes") or {}).get("openhands.managed")
            != "laminar-oidc"
        ):
            raise ValueError("An unmanaged client already uses the laminar client ID")
        realm.request("PUT", "/clients/" + client["id"], settings)
        # Keycloak may add realm default scopes on creation or keep them on PUT.
        client_path = "/clients/" + client["id"]
        for kind, allowed in (
            ("default", {"basic", "email", "profile"}),
            ("optional", set()),
        ):
            path = client_path + "/" + kind + "-client-scopes"
            for scope in realm.request("GET", path):
                if scope["name"] not in allowed:
                    realm.request("DELETE", path + "/" + scope["id"])

    realm.request(
        "PUT",
        app_path,
        {
            "fullScopeAllowed": False,
            "redirectUris": [
                u for u in app.get("redirectUris", []) if u not in callbacks
            ],
            "webOrigins": [u for u in app.get("webOrigins", []) if u not in origins],
        },
    )
    # Older realm imports also exposed the broker role to the public account console.
    broker_id = realm.client("broker")["id"]
    console_id = realm.client("account-console")["id"]
    scope_path = "/clients/" + console_id + "/scope-mappings/clients/" + broker_id
    remove = [r for r in realm.request("GET", scope_path) if r["name"] == "read-token"]
    if remove:
        realm.request("DELETE", scope_path, remove)

    # A split deployment does not run the general identity-provider importer.
    for provider in realm.request("GET", "/identity-provider/instances"):
        if provider["alias"] in {
            "github",
            "gitlab",
            "bitbucket",
            "bitbucket_data_center",
            "azure_devops",
        } and provider.get("addReadTokenRoleOnCreate"):
            provider_path = "/identity-provider/instances/" + quote(
                provider["alias"], safe=""
            )
            # Keycloak masks provider secrets in GET responses and preserves masked values on PUT.
            detail = realm.request("GET", provider_path)
            detail["addReadTokenRoleOnCreate"] = False
            realm.request("PUT", provider_path, detail)

    default = realm.request("GET", "")["defaultRole"]["id"]
    path = "/roles-by-id/" + default + "/composites"
    composites = realm.request("GET", path)
    for client_name, role in (
        ("broker", "read-token"),
        ("realm-management", "impersonation"),
    ):
        client_id = realm.client(client_name)["id"]
        remove = [
            r
            for r in composites
            if r.get("containerId") == client_id and r["name"] == role
        ]
        if remove:
            realm.request("DELETE", path, remove)


if __name__ == "__main__":
    env = os.environ
    origin = env["KEYCLOAK_SERVER_URL"].rstrip("/")
    realm = Realm(
        origin + "/admin/realms/" + quote(env["KEYCLOAK_REALM_NAME"], safe=""),
        sys.stdin.readline().strip(),
    )
    secret = env.get("LAMINAR_OIDC_CLIENT_SECRET", "")
    if secret and secret == env.get("KEYCLOAK_CLIENT_SECRET"):
        raise ValueError("Laminar requires its own confidential client secret")
    reconcile(
        realm,
        env["KEYCLOAK_CLIENT_ID"],
        env["WEB_HOST"],
        env["LAMINAR_WEB_HOST"],
        secret,
    )
