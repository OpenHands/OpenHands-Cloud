"""Tests for the Replicated Jira Data Center email domain aliases setting."""

from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG = REPO_ROOT / "replicated" / "config.yaml"
REPLICATED_OPENHANDS = REPO_ROOT / "replicated" / "openhands.yaml"


def config_item(name: str) -> dict:
    for group in yaml.safe_load(CONFIG.read_text(encoding="utf-8"))["spec"]["groups"]:
        for item in group.get("items", []):
            if item["name"] == name:
                return item
    raise AssertionError(f"no config item named {name}")


def test_aliases_are_optional_and_offered_only_for_email_match() -> None:
    item = config_item("jira_data_center_email_domain_aliases")

    assert item["type"] == "text"
    assert not item.get("required")
    assert 'ConfigOptionEquals "jira_data_center_enabled" "1"' in item["when"]
    assert 'ConfigOptionEquals "jira_data_center_link_method" "email"' in item["when"]


def test_server_receives_the_saved_aliases() -> None:
    env = yaml.safe_load(REPLICATED_OPENHANDS.read_text(encoding="utf-8"))["spec"]["values"]["env"]

    assert (
        env["JIRA_DC_EMAIL_DOMAIN_ALIASES"]
        == 'repl{{ ConfigOption "jira_data_center_email_domain_aliases" }}'
    )
