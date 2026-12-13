from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

REPLICATED_OPENHANDS = (
    Path(__file__).resolve().parents[1] / "replicated" / "openhands.yaml"
)
CHART_VALUES = (
    Path(__file__).resolve().parents[1] / "charts" / "openhands" / "values.yaml"
)


def replicated_forwarded_allow_ips() -> str:
    values = yaml.safe_load(REPLICATED_OPENHANDS.read_text())["spec"]["values"]
    return values["env"]["FORWARDED_ALLOW_IPS"]


def chart_forwarded_allow_ips() -> str:
    return yaml.safe_load(CHART_VALUES.read_text())["env"]["FORWARDED_ALLOW_IPS"]


@pytest.fixture(
    params=[replicated_forwarded_allow_ips, chart_forwarded_allow_ips],
    ids=["replicated", "helm"],
)
def forwarded_allow_ips(request) -> str:
    """The proxies the app trusts on each install type."""
    return request.param()


def seen_by_app(
    forwarded_allow_ips: str, client_ip: str, forwarded_for: str
) -> tuple[str, str]:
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
    middleware = ProxyHeadersMiddleware(app, trusted_hosts=forwarded_allow_ips)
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
def test_request_from_a_private_proxy_keeps_https_and_the_client_address(
    forwarded_allow_ips, proxy_ip
):
    assert seen_by_app(forwarded_allow_ips, proxy_ip, "203.0.113.7") == (
        "https",
        "203.0.113.7",
    )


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
    forwarded_allow_ips, peer_ip
):
    assert seen_by_app(forwarded_allow_ips, peer_ip, "203.0.113.7") == ("http", peer_ip)
