"""Tests for the Jira Data Center account-linking method in Replicated."""

from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG = REPO_ROOT / "replicated" / "config.yaml"
REPLICATED_OPENHANDS = REPO_ROOT / "replicated" / "openhands.yaml"
OAUTH_ITEMS = (
    "jira_data_center_base_url",
    "jira_data_center_client_id",
    "jira_data_center_client_secret",
)


def config_item(name: str) -> dict:
    for group in yaml.safe_load(CONFIG.read_text(encoding="utf-8"))["spec"]["groups"]:
        for item in group.get("items", []):
            if item["name"] == name:
                return item
    raise AssertionError(f"no config item named {name}")


def test_link_method_is_not_offered_and_defaults_to_oauth() -> None:
    item = config_item("jira_data_center_link_method")

    assert item["hidden"] is True
    assert item["default"] == "oauth"


def test_saved_email_choice_is_still_a_valid_value() -> None:
    choices = [choice["name"] for choice in config_item("jira_data_center_link_method")["items"]]

    assert choices == ["oauth", "email"]


def test_chart_still_follows_the_saved_link_method() -> None:
    values = yaml.safe_load(REPLICATED_OPENHANDS.read_text(encoding="utf-8"))["spec"]["values"]

    assert values["jiraDc"]["linkMethod"] == 'repl{{ ConfigOption "jira_data_center_link_method" }}'


def test_oauth_settings_are_required_for_oauth_installs() -> None:
    for name in OAUTH_ITEMS:
        item = config_item(name)

        assert item["required"] is True
        assert 'ConfigOptionEquals "jira_data_center_link_method" "oauth"' in item["when"]


def test_client_id_help_shows_this_installs_callback_url() -> None:
    help_text = config_item("jira_data_center_client_id")["help_text"]

    assert (
        '`https://{{repl ConfigOption "computed_app_hostname" }}/integration/jira-dc/callback`'
        in help_text
    )
    # The Admin Console renders help text as markdown and drops <placeholders>.
    assert "<" not in help_text
