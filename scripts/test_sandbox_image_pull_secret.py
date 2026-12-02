"""Static registry credentials must not overwrite an externally rotated secret."""

import base64
import json
from pathlib import Path
import subprocess
import tempfile

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def render(config):
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml") as values:
        yaml.safe_dump({"automation": {"enabled": False}, "config": config}, values)
        values.flush()
        return subprocess.run(
            [
                "helm",
                "template",
                "secrets",
                str(ROOT / "charts/openhands-secrets"),
                "--namespace",
                "openhands",
                "-f",
                values.name,
            ],
            capture_output=True,
            text=True,
        )


def test_static_credentials_still_render():
    result = render(
        {
            "custom_sandbox_image_registry_server": "registry.example.test",
            "custom_sandbox_image_registry_username": "AWS",
            "custom_sandbox_image_registry_password": "test-token",
        }
    )
    assert result.returncode == 0, result.stderr
    secret = next(
        doc
        for doc in yaml.safe_load_all(result.stdout)
        if doc and doc.get("metadata", {}).get("name") == "sandbox-image-pull-secret"
    )
    dockerconfig = json.loads(base64.b64decode(secret["data"][".dockerconfigjson"]))
    assert dockerconfig["auths"]["registry.example.test"]["password"] == "test-token"


@pytest.mark.parametrize("external", ["", "rotated-ecr-credentials"])
def test_no_credentials_creates_no_sandbox_secret(external):
    result = render({"custom_sandbox_image_pull_secret_name": external})
    assert result.returncode == 0, result.stderr
    assert "name: sandbox-image-pull-secret" not in result.stdout
    assert "name: rotated-ecr-credentials" not in result.stdout


def test_external_secret_wins_over_stale_static_credentials():
    result = render(
        {
            "custom_sandbox_image_pull_secret_name": "rotated-ecr-credentials",
            "custom_sandbox_image_registry_server": "registry.example.test",
            "custom_sandbox_image_registry_username": "AWS",
            "custom_sandbox_image_registry_password": "expired-token",
        }
    )
    assert result.returncode == 0, result.stderr
    assert "name: sandbox-image-pull-secret" not in result.stdout
    assert "name: rotated-ecr-credentials" not in result.stdout


def test_refuses_adopting_the_chart_managed_name():
    result = render(
        {"custom_sandbox_image_pull_secret_name": "sandbox-image-pull-secret"}
    )
    assert result.returncode != 0
    assert "must use a distinct name" in result.stderr


@pytest.mark.parametrize(
    ("enabled", "external", "server", "expected"),
    [
        ("0", "rotated-ecr-credentials", "registry.example.test", "kots-pull-secret"),
        (
            "1",
            "rotated-ecr-credentials",
            "registry.example.test",
            "rotated-ecr-credentials",
        ),
        ("1", "", "registry.example.test", "sandbox-image-pull-secret"),
        ("1", "", "", "kots-pull-secret"),
    ],
)
def test_replicated_runtime_selects_the_intended_secret(
    enabled, external, server, expected
):
    from test_replicated_llm_provider_routes import _helm_render

    spec = yaml.safe_load((ROOT / "replicated/openhands.yaml").read_text())["spec"]
    template = spec["values"]["runtime-api"]["env"]["RUNTIME_IMAGE_PULL_SECRETS"]
    template = template.replace("ImagePullSecretName", '"kots-pull-secret"')
    cfg = {
        "custom_sandbox_image_enabled": enabled,
        "custom_sandbox_image_pull_secret_name": external,
        "custom_sandbox_image_registry_server": server,
        "custom_sandbox_image_registry_username": "AWS",
        "custom_sandbox_image_registry_password": "test-token",
    }
    assert _helm_render({"selected": template}, cfg)["selected"] == expected


RESERVED = "sandbox-image-pull-secret"


def _not_reserved_pattern():
    """A Secret name other than RESERVED, without lookahead (KOTS uses RE2)."""
    letters = "abcdefghijklmnopqrstuvwxyz"
    any_char, alnum = "[a-z0-9.-]", "[a-z0-9]"

    def alnum_except(char):
        if char not in letters:
            return alnum
        i = letters.index(char)
        before = "" if i == 0 else "a" if i == 1 else f"a-{letters[i - 1]}"
        after = "" if i == 25 else "z" if i == 24 else f"{letters[i + 1]}-z"
        return f"[{before}{after}0-9]"

    def rest(i):
        if i == len(RESERVED):
            return f"{any_char}*{alnum}"
        char = RESERVED[i]
        separator = "[.]" if char == "-" else "[.-]"
        group = (
            f"(?:{alnum_except(char)}(?:{any_char}*{alnum})?"
            f"|{separator}{any_char}*{alnum}"
            f"|{char}{rest(i + 1)})"
        )
        return group if RESERVED[i - 1] == "-" else group + "?"

    first = RESERVED[0]
    return f"^$|^(?:{alnum_except(first)}(?:{any_char}*{alnum})?|{first}{rest(1)})$"


def _pull_secret_name_validation():
    config = yaml.safe_load((ROOT / "replicated/config.yaml").read_text())
    items = [item for group in config["spec"]["groups"] for item in group["items"]]
    item = next(
        i for i in items if i["name"] == "custom_sandbox_image_pull_secret_name"
    )
    return item["validation"]["regex"]


def test_admin_console_pattern_is_the_generated_one():
    assert _pull_secret_name_validation()["pattern"] == _not_reserved_pattern()


def test_admin_console_rejects_the_reserved_name_with_a_reason():
    import re

    regex = _pull_secret_name_validation()
    pattern = re.compile(regex["pattern"])
    assert not pattern.fullmatch(RESERVED)
    assert RESERVED in regex["message"]

    valid = re.compile(r"^$|^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")
    names = {"", "a", "sandbox-ecr-credentials", "x.y", "-a", "a-", "A", "a_b"}
    for i in range(len(RESERVED) + 1):
        names.add(RESERVED[:i])
        for char in "az09.-_S":
            names.add(RESERVED[:i] + char + RESERVED[i:])
            names.add(RESERVED[:i] + char + RESERVED[i + 1 :])
    for name in sorted(names):
        expected = bool(valid.fullmatch(name)) and name != RESERVED
        assert bool(pattern.fullmatch(name)) == expected, name
