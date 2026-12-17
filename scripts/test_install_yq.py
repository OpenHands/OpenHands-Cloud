import hashlib
from unittest.mock import MagicMock, Mock
from urllib.error import HTTPError, URLError

import pytest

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
    request = Mock(side_effect=error)
    monkeypatch.setattr(install_yq, "urlopen", request)
    with pytest.raises(URLError) as exc:
        install_yq.download()
    assert exc.value is error
    assert request.call_count == 4
    assert sleep.call_count == 3
    for call, base in zip(sleep.call_args_list, (5, 10, 20)):
        assert base <= call.args[0] <= 2 * base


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
