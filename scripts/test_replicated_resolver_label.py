"""Tests for the resolver-label configuration contract."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
OPENHANDS_CHART = REPO_ROOT / "charts" / "openhands"
REPLICATED_OPENHANDS = REPO_ROOT / "replicated" / "openhands.yaml"
REPLICATED_CONFIG = REPO_ROOT / "replicated" / "config.yaml"


def render_openhands_deployment(resolver_label: str | None) -> str:
    command = [
        "helm",
        "template",
        "openhands",
        str(OPENHANDS_CHART),
        "--set",
        "automation.enabled=false",
        "--show-only",
        "templates/deployment.yaml",
    ]
    if resolver_label is not None:
        command.extend(
            [
                "--set-string",
                f"integrations.resolverLabel={resolver_label}",
            ]
        )

    result = subprocess.run(
        command,
        check=True,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    return result.stdout


def rendered_env_values(manifest: str, env_name: str) -> list[str]:
    return re.findall(
        rf"(?m)^\s+- name: {re.escape(env_name)}\n\s+value: \"?([^\"\n]+)\"?$",
        manifest,
    )


@pytest.mark.parametrize("resolver_label", [None, ""])
def test_chart_sets_no_resolver_label_unless_one_is_configured(
    resolver_label: str | None,
) -> None:
    manifest = render_openhands_deployment(resolver_label)

    assert "OH_RESOLVER_LABEL" not in manifest


def test_chart_renders_a_configured_resolver_label() -> None:
    manifest = render_openhands_deployment("custom-openhands")

    assert set(rendered_env_values(manifest, "OH_RESOLVER_LABEL")) == {
        "custom-openhands"
    }


def test_replicated_passes_resolver_label_to_chart_integrations() -> None:
    values = REPLICATED_OPENHANDS.read_text(encoding="utf-8")

    assert (
        "    integrations:\n"
        "      resolverLabel: 'repl{{ ConfigOption \"openhands_resolver_label\" }}'"
    ) in values
    assert "OH_RESOLVER_LABEL:" not in values


def test_replicated_resolver_label_option_is_empty_by_default() -> None:
    config = REPLICATED_CONFIG.read_text(encoding="utf-8")

    option = config.split("- name: openhands_resolver_label\n", 1)[1]
    option = option.split("- name: ", 1)[0]

    assert "default:" not in option
