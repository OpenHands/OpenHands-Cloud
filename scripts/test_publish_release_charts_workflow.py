"""Workflow contract tests for stable chart publication."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
from ruamel.yaml import YAML


REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "publish-release-charts.yml"
DOCS = REPO_ROOT / "docs" / "staging-chart-bumps.md"
DEVELOPMENT_DOCS = REPO_ROOT / "docs" / "development-chart-bumps.md"
README = REPO_ROOT / "README.md"
APP_DOCS = REPO_ROOT / "scripts" / "create_chart_bump_dispatcher" / "README.md"
DEV_JOB = "dispatch-development-chart-bump"
TOKEN_ACTION = (
    "actions/create-github-app-token@"
    "bcd2ba49218906704ab6c1aa796996da409d3eb1"
)
CHECKOUT_ACTION = "actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5"
HELM_ACTION = "azure/setup-helm@5119fcb9089d432beecbf79bb2c7915207344b78"


def workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def docs_text() -> str:
    return DOCS.read_text(encoding="utf-8")


def load_workflow() -> dict:
    return YAML(typ="safe").load(WORKFLOW.read_text(encoding="utf-8"))


def step_by_id(job: dict, step_id: str) -> dict:
    return next(step for step in job["steps"] if step.get("id") == step_id)


def step_by_name(job: dict, name: str) -> dict:
    return next(step for step in job["steps"] if step["name"] == name)


def test_openhands_release_dispatches_staging_bump_after_publish() -> None:
    text = workflow_text()

    assert "component: ${{ steps.parse.outputs.component }}" in text
    assert "version: ${{ steps.parse.outputs.version }}" in text
    assert "source-sha: ${{ steps.source.outputs.sha }}" in text

    assert "needs: publish" in text
    assert "if: ${{ needs.publish.outputs.component == 'openhands' }}" in text
    assert "environment: staging-chart-bump-dispatcher" in text
    assert "staging-chart-dispatch" not in text
    assert "STAGING_CHART_BUMP_DISPATCHER_APP_ID" in text
    assert "STAGING_CHART_BUMP_DISPATCHER_APP_PRIVATE_KEY" in text
    assert "STAGING_CHART_DISPATCHER_APP_ID" not in text
    assert "STAGING_CHART_DISPATCHER_APP_PRIVATE_KEY" not in text
    assert (
        "uses: actions/create-github-app-token@bcd2ba49218906704ab6c1aa796996da409d3eb1"
        in text
    )
    assert "uses: actions/create-github-app-token@v3" not in text
    assert "permission-contents: write" in text

    assert "/repos/OpenHands/saas-deploy/dispatches" in text
    assert "event_type=bump-chart-to-staging" in text
    assert "client_payload[chart]=${COMPONENT}" in text
    assert "client_payload[version]=${VERSION}" in text
    assert "client_payload[environment]=staging" in text
    assert "client_payload[source-repo]=${SOURCE_REPO}" in text
    assert "client_payload[source-sha]=${SOURCE_SHA}" in text


def test_staging_chart_bump_docs_use_environment_secret_names() -> None:
    text = docs_text()

    assert "STAGING_CHART_BUMP_DISPATCHER_APP_ID" in text
    assert "STAGING_CHART_BUMP_DISPATCHER_APP_PRIVATE_KEY" in text
    assert "STAGING_CHART_DISPATCHER_APP_ID" not in text
    assert "STAGING_CHART_DISPATCHER_APP_PRIVATE_KEY" not in text


def test_development_dispatch_runs_only_after_openhands_publish() -> None:
    job = load_workflow()["jobs"][DEV_JOB]

    assert job["needs"] == "publish"
    condition = " ".join(job["if"].split())
    assert condition == (
        "${{ needs.publish.result == 'success' && "
        "needs.publish.outputs.component == 'openhands' && "
        "github.actor_id == '290150379' }}"
    )
    assert job["environment"] == "dev-chart-bump-dispatcher"
    assert job["permissions"] == {"contents": "read"}
    assert job["timeout-minutes"] == 5


def test_development_dispatcher_token_is_environment_scoped_and_minimal() -> None:
    job = load_workflow()["jobs"][DEV_JOB]
    token = step_by_id(job, "dispatcher-token")

    assert token["uses"] == TOKEN_ACTION
    assert token["with"] == {
        "app-id": "${{ secrets.CHART_BUMP_DISPATCHER_APP_ID }}",
        "private-key": "${{ secrets.CHART_BUMP_DISPATCHER_APP_PRIVATE_KEY }}",
        "owner": "OpenHands",
        "repositories": "saas-deploy",
        "permission-contents": "write",
    }
    assert "STAGING_CHART_BUMP_DISPATCHER" not in str(job)
    assert len(job["steps"]) == 2
    assert "actions/checkout" not in str(job)
    assert "continue-on-error" not in job


def test_development_dispatch_payload_matches_receiver_contract(tmp_path: Path) -> None:
    job = load_workflow()["jobs"][DEV_JOB]
    dispatch = step_by_name(job, "Dispatch bump-chart-to-development")

    assert dispatch["shell"] == "bash"
    assert dispatch.get("continue-on-error", False) is False
    assert dispatch["env"] == {
        "GH_TOKEN": "${{ steps.dispatcher-token.outputs.token }}",
        "COMPONENT": "${{ needs.publish.outputs.component }}",
        "VERSION": "${{ needs.publish.outputs.version }}",
        "SOURCE_REPO": "${{ github.repository }}",
        "SOURCE_SHA": "${{ needs.publish.outputs.source-sha }}",
    }

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture = tmp_path / "gh-args"
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$@" > "$GH_CAPTURE"\n'
        'exit "${GH_EXIT_CODE:-0}"\n',
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)

    environment = os.environ.copy()
    environment.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{environment['PATH']}",
            "GH_CAPTURE": str(capture),
            "GH_TOKEN": "fake-local-token",
            "COMPONENT": "openhands",
            "VERSION": "0.20.0",
            "SOURCE_REPO": "OpenHands/OpenHands-Cloud",
            "SOURCE_SHA": "a" * 40,
        }
    )

    command = [
        "bash",
        "--noprofile",
        "--norc",
        "-e",
        "-o",
        "pipefail",
        "-c",
        dispatch["run"],
    ]
    result = subprocess.run(
        command,
        check=False,
        capture_output=True,
        env=environment,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert capture.read_text(encoding="utf-8").splitlines() == [
        "api",
        "--method",
        "POST",
        "/repos/OpenHands/saas-deploy/dispatches",
        "-f",
        "event_type=bump-chart-to-development",
        "-f",
        "client_payload[chart]=openhands",
        "-f",
        "client_payload[version]=0.20.0",
        "-f",
        "client_payload[environment]=development",
        "-f",
        "client_payload[source-repo]=OpenHands/OpenHands-Cloud",
        "-f",
        f"client_payload[source-sha]={'a' * 40}",
    ]

    failure = subprocess.run(
        command,
        check=False,
        capture_output=True,
        env=environment | {"GH_EXIT_CODE": "23"},
        text=True,
    )

    assert failure.returncode == 23


def test_development_and_staging_dispatches_are_independent_siblings() -> None:
    jobs = load_workflow()["jobs"]
    development = jobs[DEV_JOB]
    staging = jobs["dispatch-staging-chart-bump"]

    assert development["needs"] == staging["needs"] == "publish"
    assert development["environment"] == "dev-chart-bump-dispatcher"
    assert staging["environment"] == "staging-chart-bump-dispatcher"


def test_chart_publish_supply_chain_uses_immutable_action_revisions() -> None:
    workflow = load_workflow()
    publish = workflow["jobs"]["publish"]
    actions = {step["uses"] for step in publish["steps"] if "uses" in step}
    all_actions = {
        step["uses"]
        for job in workflow["jobs"].values()
        for step in job["steps"]
        if "uses" in step
    }
    checkout = step_by_name(publish, "Checkout (at the release tag)")
    helm = step_by_name(publish, "Set up Helm")

    assert CHECKOUT_ACTION in actions
    assert HELM_ACTION in actions
    assert all(
        re.fullmatch(r"[^@\s]+@[0-9a-f]{40}", action) for action in all_actions
    )
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    assert checkout["with"]["persist-credentials"] is False
    assert helm["with"]["version"] == "v3.18.4"


def test_development_sender_docs_match_live_app_and_environment() -> None:
    assert DEVELOPMENT_DOCS.is_file(), "development sender docs are missing"
    text = DEVELOPMENT_DOCS.read_text(encoding="utf-8")

    assert "dev-chart-bump-dispatcher" in text
    assert "CHART_BUMP_DISPATCHER_APP_ID" in text
    assert "CHART_BUMP_DISPATCHER_APP_PRIVATE_KEY" in text
    assert "bump-chart-to-development" in text
    assert "environment=development" in text
    assert "accepted the dispatch" in text
    assert "does not mean" in text
    assert "without starting a receiver run" in text
    assert "tag ruleset" not in text.lower()
    assert "openhands-release-bot[bot]" in text
    assert "290150379" in text
    assert "docs/development-chart-bumps.md" in README.read_text(encoding="utf-8")

    app_docs = APP_DOCS.read_text(encoding="utf-8")
    assert "--app-name dev-chart-bump-dispatcher" in app_docs
    assert "saas-deploy-dev-chart-dispatcher-openhands" not in app_docs


@pytest.mark.parametrize(
    ("failures", "random_value", "delays", "exit_code"),
    [
        (0, 0, [], 0),
        (1, 0, [5], 0),
        (3, 4, [9, 14, 24], 0),
        (3, 20, [7, 19, 40], 0),
        (4, 0, [5, 10, 20], 23),
        ("package", 0, [], 17),
    ],
)
def test_release_retries_only_push(tmp_path, failures, random_value, delays, exit_code):
    job = load_workflow()["jobs"]["publish"]
    step = step_by_name(job, "Publish release chart to GHCR")
    # Unsetting Bash's special RANDOM variable lets us supply predictable jitter.
    stubs = """
        unset RANDOM
        RANDOM=$JITTER
        pushes=0
        mktemp() {
            mkdir "$TMPDIR/registry"
            echo "$TMPDIR/registry"
        }
        helm() {
            echo "helm $*"
            if [[ $1 == registry ]]; then
                [[ $(cat) == fake ]] || return 15
                [[ $HELM_REGISTRY_CONFIG == "$TMPDIR/registry/config.json" ]] || return 16
                touch "$HELM_REGISTRY_CONFIG"
            elif [[ $1 == package && $FAILURES == package ]]; then
                return 17
            elif [[ $1 == push ]]; then
                pushes=$((pushes + 1))
                if (( pushes <= FAILURES )); then return 23; fi
            fi
        }
        sleep() { echo "sleep $1"; }
    """
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", stubs + step["run"]],
        env=os.environ | {
            "TMPDIR": str(tmp_path),
            "GITHUB_ACTOR": "bot",
            "GH_TOKEN": "fake",
            "GITHUB_REPOSITORY_OWNER": "OpenHands",
            "CHART_PATH": "charts/openhands",
            "COMPONENT": "openhands",
            "VERSION": "0.138.0",
            "FAILURES": str(failures),
            "JITTER": str(random_value),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == exit_code, result.stderr
    assert not (tmp_path / "registry").exists()
    push = "helm push openhands-0.138.0.tgz oci://ghcr.io/openhands/helm-charts"
    expected = [
        "helm registry login ghcr.io --username bot --password-stdin",
        "helm dependency update charts/openhands",
        "helm package charts/openhands --version 0.138.0",
    ]
    if failures != "package":
        expected.append(push)
    for delay in delays:
        expected.extend([f"sleep {delay}", push])
    assert [
        line for line in result.stdout.splitlines() if not line.startswith("::warning::")
    ] == expected
