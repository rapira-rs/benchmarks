"""Shared fixtures and test helpers for the Python test suite."""

import hashlib
import io
import json
import tarfile
from pathlib import Path
from typing import Self

from rig.rig import Rig
from rig.ssh import Host, SshError

SERVER = Host("server", "203.0.113.10", "10.0.0.1")
LOADERS = (Host("loader-1", "203.0.113.11", "10.0.0.2"), Host("loader-2", "203.0.113.12", "10.0.0.3"))
RIG = Rig(SERVER, LOADERS, "c3d-highcpu-16", "c3d-highcpu-8", "fedora-cloud/fedora-cloud-44-20261115-0-x86-64", Path("terraform/rig-key.pem"), "rapira-bench", "europe-west4-a")

SHA = "abc1234567890123456789012345678901234567"
VERSION = "0.8.1-nightly.abc1234"
ASSET = f"rapira-v{VERSION}-php8.6-linux-x86_64.tar.gz"
SUMS = f"rapira-v{VERSION}-SHA256SUMS.txt"


class FakeResponse:
    """Minimal context-manager HTTP response stub for urllib.request.urlopen mocks."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    def read(self) -> bytes:
        return self.body

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


class FakeBoxes:
    """Replies by (host name, command prefix); "*" matches any host. A list reply is consumed once per call."""

    def __init__(self, table: dict) -> None:
        self.table = table
        self.cursors: dict[tuple[str, str], int] = {}
        self.calls: list[tuple[str, str]] = []
        self.copies: list[tuple[str, str]] = []

    def reply(self, host: Host, cmd: str) -> str:
        self.calls.append((host.name, cmd))
        for name in (host.name, "*"):
            for key, value in self.table.items():
                key_host, prefix = key
                if key_host == name and cmd.startswith(prefix):
                    if isinstance(value, list):
                        idx = self.cursors.get(key, 0)
                        item = value[min(idx, len(value) - 1)]
                        self.cursors[key] = idx + 1
                    else:
                        item = value
                    if isinstance(item, BaseException):
                        raise item
                    return item(cmd) if callable(item) else item
        raise AssertionError(f"unexpected call on {host.name}: {cmd}")

    def run(self, host: Host, cmd: str, *, timeout: float | None = None) -> str:
        return self.reply(host, cmd)

    def run_many(self, jobs: list[tuple[Host, str]], *, timeout: float | None = None) -> list[str | SshError]:
        results: list[str | SshError] = []
        for host, cmd in jobs:
            try:
                results.append(self.reply(host, cmd))
            except SshError as exc:
                results.append(exc)
        return results

    def copy_from(self, host: Host, remote: str, local: Path) -> None:
        self.copies.append((host.name, remote))
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text(f"copy of {remote}\n")


def release(
    directory: Path,
    binary: bytes,
    *,
    asset: str = ASSET,
    sums: str = SUMS,
    php_version: str | bytes | None = "8.6.1",
    pgo_meta: dict | None = None,
) -> None:
    """Create a release tarball and SHA256SUMS.txt in directory."""
    directory.mkdir(parents=True, exist_ok=True)
    archive = directory / asset
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("rapira/bin/rapira")
        info.size = len(binary)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(binary))
        if php_version is not None:
            data = php_version if isinstance(php_version, bytes) else f"{php_version}\n".encode()
            ver_info = tarfile.TarInfo("rapira/share/php/PHP_VERSION.txt")
            ver_info.size = len(data)
            ver_info.mode = 0o644
            tar.addfile(ver_info, io.BytesIO(data))
        if pgo_meta is not None:
            data = json.dumps(pgo_meta).encode("utf-8")
            pgo_info = tarfile.TarInfo("rapira/share/rapira/pgo.json")
            pgo_info.size = len(data)
            pgo_info.mode = 0o644
            tar.addfile(pgo_info, io.BytesIO(data))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (directory / sums).write_text(f"{digest}  {asset}\n")
