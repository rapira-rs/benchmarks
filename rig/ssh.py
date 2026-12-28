"""ssh and scp to the rig boxes."""

import io
import shlex
import subprocess
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

USER = "fedora"
KNOWN_HOSTS = ".ssh-known-hosts"
RIG_DIR = "bench-rig"
# Only the runtime directories are staged onto the rig VMs.
RIG_PATHS = ("box", "loader", "servers", "apps")
OPTIONS = (
    "StrictHostKeyChecking=accept-new",
    f"UserKnownHostsFile={KNOWN_HOSTS}",
    "ControlMaster=auto",
    "ControlPath=.ssh-cm-%h",
    "ControlPersist=10m",
    "ConnectTimeout=5",
    "LogLevel=ERROR",
)
TAIL_LINES = 20


@dataclass(frozen=True)
class Host:
    name: str
    public_ip: str
    private_ip: str


class SshError(RuntimeError):
    """A remote command failed. The message names the host."""


def _tail(text: str) -> str:
    return "\n".join(text.strip().splitlines()[-TAIL_LINES:])


def tree_files(root: Path, paths: tuple[str, ...] = ()) -> list[str]:
    """Tracked and untracked files of the git tree at root, without ignored and deleted files."""
    path_args = ("--", *paths) if paths else ()

    def git(*args: str) -> set[str]:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "-z", *args, *path_args], capture_output=True, check=True)
        return {name for name in out.stdout.decode().split("\0") if name}

    return sorted(git("-co", "--exclude-standard") - git("-d"))


def tree_tar(root: Path, paths: tuple[str, ...] = ()) -> bytes:
    """A gzip tar of the tree_files of root, with their mode bits."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in tree_files(root, paths):
            tar.add(root / name, arcname=name, recursive=False)
    return buf.getvalue()


class SshClient:
    """SSH and SCP runner bound to one private key file."""

    def __init__(self, key_file: Path) -> None:
        self.key_file = key_file

    def _options(self) -> list[str]:
        argv = ["-i", str(self.key_file), "-o", f"User={USER}"]
        for option in OPTIONS:
            argv += ["-o", option]
        return argv

    def ssh_argv(self, host: Host, cmd: str) -> list[str]:
        """The ssh command line that runs cmd on host."""
        return ["ssh", *self._options(), host.public_ip, cmd]

    def run(self, host: Host, cmd: str, *, timeout: float | None = None, stdin: bytes | None = None) -> str:
        """Run cmd on host and return its stdout. Raise SshError on a nonzero exit or a timeout."""
        # Without input the remote command reads /dev/null, so parallel calls do not read the terminal.
        feed = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
        try:
            proc = subprocess.run(self.ssh_argv(host, cmd), capture_output=True, timeout=timeout, check=False, **feed)
        except subprocess.TimeoutExpired as exc:
            raise SshError(f"{host.name}: timeout after {timeout} s: {cmd}") from exc
        out = proc.stdout.decode(errors="replace")
        if proc.returncode != 0:
            err = proc.stderr.decode(errors="replace")
            # The stderr tail comes last: its last line is the ERROR line of a failed box script.
            tails = [_tail(text) for text in (out, err) if text.strip()]
            raise SshError("\n".join([f"{host.name}: exit {proc.returncode}: {cmd}", *tails]))
        return out

    def run_many(self, jobs: list[tuple[Host, str]], *, timeout: float | None = None) -> list[str | SshError]:
        """Run the jobs in parallel. Each result is the stdout or the SshError, in job order."""
        if not jobs:
            return []

        def one(job: tuple[Host, str]) -> str | SshError:
            try:
                return self.run(job[0], job[1], timeout=timeout)
            except SshError as exc:
                return exc

        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            return list(pool.map(one, jobs))

    def wait_ssh(self, host: Host, *, tries: int = 60, delay_s: float = 5) -> None:
        """Wait until host accepts ssh. Raise SshError after the last try."""
        for _ in range(tries - 1):
            try:
                self.run(host, "true", timeout=30)
                return
            except SshError:
                time.sleep(delay_s)
        self.run(host, "true", timeout=30)

    def _unpack(self, host: Host, data: bytes, dest: str) -> None:
        q = shlex.quote(dest)
        self.run(host, f"rm -rf {q} && mkdir -p {q} && tar -xzf - -C {q}", stdin=data)

    def stage_dir(self, root: Path, host: Host, dest: str) -> None:
        """Replace ~/dest on host with the git tree at root."""
        self._unpack(host, tree_tar(root), dest)

    def stage_tree(self, hosts: list[Host]) -> None:
        """Copy the runtime directories of this repository to ~/bench-rig on each host in parallel."""
        if not hosts:
            return
        data = tree_tar(Path("."), RIG_PATHS)
        with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
            list(pool.map(lambda host: self._unpack(host, data, RIG_DIR), hosts))

    def copy_to(self, host: Host, local: Path, remote: str) -> None:
        """Copy a local file or directory to remote with scp."""
        proc = subprocess.run(["scp", "-qr", *self._options(), str(local.resolve()), f"{host.public_ip}:{remote}"], capture_output=True, check=False)
        if proc.returncode != 0:
            raise SshError(f"{host.name}: scp {local} failed\n{_tail(proc.stderr.decode(errors='replace'))}")

    def copy_from(self, host: Host, remote: str, local: Path) -> None:
        """Copy one remote file to local with scp."""
        local.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(["scp", "-q", *self._options(), f"{host.public_ip}:{remote}", str(local)], capture_output=True, check=False)
        if proc.returncode != 0:
            raise SshError(f"{host.name}: scp {remote} failed\n{_tail(proc.stderr.decode(errors='replace'))}")
