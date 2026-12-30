"""Install yq for Linux x64 GitHub runners missing the bundled v4 CLI."""

import hashlib
import os
import random
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

URL = "https://github.com/mikefarah/yq/releases/download/v4.50.1/yq_linux_amd64"
SHA256 = "c7a1278e6bbc4924f41b56db838086c39d13ee25dcb22089e7fbf16ac901f0d4"


def retry_delay(headers, attempt):
    retry = headers.get("Retry-After", "")
    if retry.isdigit():
        return int(retry) + 1
    reset = headers.get("X-RateLimit-Reset", "")
    if reset.isdigit():
        epoch = int(reset)
        if epoch > 10**12:
            epoch /= 1000
        return max(0, epoch - time.time()) + 1
    base = 5 * 2 ** (attempt - 1)
    return random.randint(base, 2 * base)


def download():
    for attempt in range(1, 5):
        try:
            with urlopen(URL, timeout=30) as response:
                return response.read()
        except (URLError, TimeoutError, ConnectionError) as error:
            if attempt == 4:
                raise
            headers = {}
            if isinstance(error, HTTPError):
                headers = error.headers
                throttled = error.code == 403 and (
                    "Retry-After" in headers
                    or headers.get("X-RateLimit-Remaining") == "0"
                )
                if not throttled and error.code not in (408, 429, 500, 502, 503, 504):
                    raise
            delay = retry_delay(headers, attempt)
            if delay > 120:  # A shorter wait would violate the server’s retry window.
                raise
            print(
                f"::warning::yq download {attempt}/4 failed ({error}). Retrying in {delay:g}s.",
                flush=True,
            )
            time.sleep(delay)


def main():
    data = download()
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise SystemExit("yq checksum mismatch")
    directory = Path(tempfile.mkdtemp(dir=os.environ["RUNNER_TEMP"]))
    binary = directory / "yq"
    binary.write_bytes(data)
    binary.chmod(0o755)
    with open(os.environ["GITHUB_PATH"], "a") as path:
        print(directory, file=path)


if __name__ == "__main__":
    main()
