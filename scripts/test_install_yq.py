import hashlib
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, Mock, call
from urllib.error import HTTPError, URLError

import pytest
import yaml

import install_yq


def failure(code, **headers):
    return HTTPError(install_yq.URL, code, "failed", headers, None)


@pytest.fixture
def sleep(monkeypatch):
    mock = Mock()
    monkeypatch.setattr(install_yq.time, "sleep", mock)
    return mock


def test_retry_then_install(monkeypatch, tmp_path, sleep):
    response = MagicMock()
    response.__enter__.return_value.read.return_value = b"binary"
    limited = failure(429, **{"Retry-After": "8", "X-RateLimit-Reset": "9999999999"})
    monkeypatch.setattr(install_yq, "urlopen", Mock(side_effect=[limited, response]))
    monkeypatch.setattr(install_yq, "SHA256", hashlib.sha256(b"binary").hexdigest())
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    path = tmp_path / "path"
    monkeypatch.setenv("GITHUB_PATH", str(path))
    install_yq.main()
    sleep.assert_called_once_with(9)
    binary = tmp_path / path.read_text().strip() / "yq"
    assert binary.read_bytes() == b"binary"
    assert binary.stat().st_mode & 0o100


@pytest.mark.parametrize("error", [failure(429), failure(503), URLError("offline")])
def test_exhaustion(monkeypatch, sleep, error):
    jitter = Mock(side_effect=lambda low, high: high)
    monkeypatch.setattr(install_yq.random, "randint", jitter)
    request = Mock(side_effect=error)
    monkeypatch.setattr(install_yq, "urlopen", request)
    with pytest.raises(URLError) as exc:
        install_yq.download()
    assert exc.value is error
    assert request.call_count == 4
    assert jitter.call_args_list == [call(5, 10), call(10, 20), call(20, 40)]
    assert sleep.call_args_list == [call(10), call(20), call(40)]


@pytest.mark.parametrize("reset", ["1800000010", "1800000010000"])
def test_rate_limit_reset(monkeypatch, reset):
    monkeypatch.setattr(install_yq.time, "time", lambda: 1800000000)
    assert install_yq.retry_delay({"X-RateLimit-Reset": reset}, 1) == 11


@pytest.mark.parametrize(
    "error", [failure(403), failure(404), failure(429, **{"Retry-After": "3600"})]
)
def test_fail_fast(monkeypatch, sleep, error):
    monkeypatch.setattr(install_yq, "urlopen", Mock(side_effect=error))
    with pytest.raises(HTTPError):
        install_yq.download()
    sleep.assert_not_called()


def test_bad_checksum(monkeypatch):
    monkeypatch.setattr(install_yq, "download", lambda: b"corrupt")
    with pytest.raises(SystemExit, match="checksum mismatch"):
        install_yq.main()


def test_throttled_403_after_first_retry(monkeypatch, sleep):
    monkeypatch.setattr(install_yq.time, "time", lambda: 1800000000)
    limited = failure(
        403, **{"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1800000060"}
    )
    request = Mock(
        side_effect=[failure(429, **{"Retry-After": "3"}), limited, failure(404)]
    )
    monkeypatch.setattr(install_yq, "urlopen", request)
    with pytest.raises(HTTPError) as exc:
        install_yq.download()
    assert exc.value.code == 404
    assert sleep.call_args_list == [call(4), call(61)]


@pytest.mark.parametrize(
    "version, install", [("v4.50.1", False), ("v3.4.1", True), ("", True)]
)
def test_workflow_uses_runner_yq_v4(tmp_path, version, install):
    workflow = (
        Path(__file__).resolve().parents[1]
        / ".github/workflows/release-replicated-unstable.yml"
    )
    steps = yaml.safe_load(workflow.read_text())["jobs"]["release"]["steps"]
    step = next(step for step in steps if step["name"] == "Install yq")
    if version:
        yq = tmp_path / "yq"
        yq.write_text(
            f"#!/bin/sh\necho 'yq (https://github.com/mikefarah/yq/) version {version}'\n"
        )
        yq.chmod(0o755)
    python = tmp_path / "python3"
    python.write_text('#!/bin/sh\necho "$@"\n')
    python.chmod(0o755)
    (tmp_path / "grep").symlink_to("/usr/bin/grep")
    result = subprocess.run(
        ["/bin/bash", "-ec", step["run"]],
        env={"PATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    assert result.stdout == ("scripts/install_yq.py\n" if install else "")
