"""Regression test for OSS-15742.

The lmnr-helm app-server chart's nginx sidecar proxies to
`appServer.nginx.proxyUpstreamHost`, which upstream defaults to the hostname
``localhost``. On nodes where ``localhost`` resolves to the IPv6 loopback
(``::1``) before ``127.0.0.1``, the sidecar's `proxy_pass` fails with
`connect() failed (111: Connection refused)` because the Rust app-server only
listens on IPv4. Pin the proxy target to the IPv4 loopback explicitly so the
in-pod hop never depends on how the node resolves ``localhost``.
"""

from __future__ import annotations

from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
REPLICATED_OPENHANDS = REPO_ROOT / "replicated" / "openhands.yaml"


def test_replicated_pins_laminar_nginx_proxy_host_to_ipv4() -> None:
    values = REPLICATED_OPENHANDS.read_text(encoding="utf-8")

    assert (
        "appServer:\n"
        "            loadBalancer:\n"
        "              enabled: false\n"
        "            nginx:\n"
        '              proxyUpstreamHost: "127.0.0.1"\n'
    ) in values
