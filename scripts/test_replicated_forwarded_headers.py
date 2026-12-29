from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

REPLICATED_OPENHANDS = (
    Path(__file__).resolve().parents[1] / "replicated" / "openhands.yaml"
)
EMBEDDED_CLUSTER = REPLICATED_OPENHANDS.with_name("embedded-cluster.yaml")


def forwarded_allow_ips() -> str:
    values = yaml.safe_load(REPLICATED_OPENHANDS.read_text())["spec"]["values"]
    return values["env"]["FORWARDED_ALLOW_IPS"]


def traefik_values() -> dict:
    extensions = yaml.safe_load(EMBEDDED_CLUSTER.read_text())["spec"]["extensions"]
    traefik = next(c for c in extensions["helm"]["charts"] if c["name"] == "traefik")
    return yaml.safe_load(traefik["values"])


def seen_by_app(client_ip: str, forwarded_for: str) -> tuple[str, str]:
    seen: dict[str, tuple[str, str]] = {}

    async def app(scope, receive, send):
        seen["request"] = (scope["scheme"], scope["client"][0])

    scope = {
        "type": "http",
        "scheme": "http",
        "client": (client_ip, 5555),
        "headers": [
            (b"x-forwarded-proto", b"https"),
            (b"x-forwarded-for", forwarded_for.encode()),
        ],
    }
    middleware = ProxyHeadersMiddleware(app, trusted_hosts=forwarded_allow_ips())
    asyncio.run(middleware(scope, None, None))
    return seen["request"]


@pytest.mark.parametrize(
    "proxy_ip",
    [
        "10.0.0.1",
        "10.244.13.140",
        "10.255.255.254",
        "172.16.0.1",
        "172.20.0.5",
        "172.31.255.254",
        "192.168.0.1",
        "192.168.1.9",
        "192.168.255.254",
    ],
)
def test_request_from_a_private_proxy_keeps_https_and_the_client_address(proxy_ip):
    assert seen_by_app(proxy_ip, "203.0.113.7") == ("https", "203.0.113.7")


@pytest.mark.parametrize(
    "peer_ip",
    [
        "9.255.255.254",
        "11.0.0.1",
        "172.15.255.254",
        "172.32.0.1",
        "192.167.255.254",
        "192.169.0.1",
        "198.51.100.9",
    ],
)
def test_request_from_outside_private_ranges_keeps_the_peer_address_and_scheme(
    peer_ip,
):
    assert seen_by_app(peer_ip, "203.0.113.7") == ("http", peer_ip)


def test_traefik_receives_the_callers_address_instead_of_a_node_address():
    service = traefik_values()["service"]

    assert service["spec"]["externalTrafficPolicy"] == "Local"


def test_every_node_runs_traefik_so_none_drops_the_traffic_it_receives():
    deployment = traefik_values()["deployment"]

    assert deployment["kind"] == "DaemonSet"


def test_sandboxes_cannot_connect_to_the_app_directly():
    values = yaml.safe_load(REPLICATED_OPENHANDS.read_text())["spec"]["values"]

    assert values["appNetworkPolicy"]["enabled"] is True
