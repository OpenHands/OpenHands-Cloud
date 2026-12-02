"""The Replicated app trusts Traefik's forwarded headers from private networks only.

Traefik ends TLS and forwards to the app over http. Without trust, the app sees
scheme ``http`` and the proxy's address, so the invite link redirects to an
``http://`` page and the per-IP rate limit shares one bucket. The setting is
checked through uvicorn's own proxy-header handling.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

REPLICATED_OPENHANDS = (
    Path(__file__).resolve().parents[1] / "replicated" / "openhands.yaml"
)


def forwarded_allow_ips() -> str:
    values = yaml.safe_load(REPLICATED_OPENHANDS.read_text())["spec"]["values"]
    return values["env"]["FORWARDED_ALLOW_IPS"]


def seen_by_app(client_ip: str, forwarded_for: str) -> tuple[str, str]:
    """The scheme and client address the app sees for a request behind a proxy."""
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
    ["10.244.13.140", "172.20.0.5", "192.168.1.9"],
)
def test_request_from_a_private_proxy_keeps_https_and_the_client_address(proxy_ip):
    assert seen_by_app(proxy_ip, "203.0.113.7") == ("https", "203.0.113.7")


def test_request_from_a_public_address_is_not_trusted():
    assert seen_by_app("198.51.100.9", "1.2.3.4") == ("http", "198.51.100.9")
