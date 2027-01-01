#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.12"
# dependencies = ["PyYAML", "pytest"]
# ///
"""Budget policy changes must take effect on the next authenticated request."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_helm_and_replicated_disable_stale_authorization_cache():
    values = yaml.safe_load((ROOT / "charts/openhands/values.yaml").read_text())
    documents = yaml.safe_load_all((ROOT / "replicated/openhands.yaml").read_text())
    chart = next(doc for doc in documents if doc and doc.get("kind") == "HelmChart")
    assert values["litellm-helm"]["image"]["repository"] == "ghcr.io/berriai/litellm"
    assert values["litellm-helm"]["image"]["tag"] == (
        "1.114.3@sha256:7a0601d48a654c4712630e5aa91a3c1cf65194b5dbf9d91a29922e91a064021a"
    )
    replicated_image = chart["spec"]["values"]["litellm-helm"]["image"]
    assert "tag" not in replicated_image
    assert replicated_image["repository"].endswith("/ghcr.io/berriai/litellm")
    for config in [values, chart["spec"]["values"]]:
        settings = config["litellm-helm"]["proxy_config"]["general_settings"]
        assert settings["user_api_key_cache_ttl"] == 0
    for entry in chart["spec"].get("optionalValues", []):
        proxy = entry.get("values", {}).get("litellm-helm")
        if proxy is not None:
            assert entry.get("recursiveMerge") is True
            settings = proxy.get("proxy_config", {}).get("general_settings", {})
            assert settings.get("user_api_key_cache_ttl", 0) == 0
