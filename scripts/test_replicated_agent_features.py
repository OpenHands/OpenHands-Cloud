"""Tests for the Replicated Agent Features options.

A self-hosted OpenHands Enterprise instance always has Agent Profiles and
Organization MCP Servers, so the Admin Console has no option for either and
the release passes none of their web client flags to the app.
"""

from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG = REPO_ROOT / "replicated" / "config.yaml"
REPLICATED_OPENHANDS = REPO_ROOT / "replicated" / "openhands.yaml"
ALWAYS_ON_OPTIONS = {"agent_profiles_enabled", "org_mcp_servers_enabled"}
ALWAYS_ON_FLAGS = {
    "OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_AGENT_PROFILES_PAGE",
    "OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_AGENT_CONTEXT_PAGE",
    "OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_ORG_AGENT_PROFILES",
    "OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_ORG_MCP_SERVERS",
}


def config_item_names() -> set[str]:
    groups = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))["spec"]["groups"]
    return {item["name"] for group in groups for item in group.get("items", [])}


def test_admin_console_has_no_option_for_the_always_on_features() -> None:
    names = config_item_names()

    assert not ALWAYS_ON_OPTIONS & names


def test_release_passes_no_flag_for_the_always_on_features() -> None:
    env = yaml.safe_load(REPLICATED_OPENHANDS.read_text(encoding="utf-8"))["spec"]["values"]["env"]

    assert not ALWAYS_ON_FLAGS & set(env)
