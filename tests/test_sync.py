"""Tests of `python3 -m rig sync`: staging the local core tree and building on the server."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rig.__main__ import main
from rig.ssh import SshError
from tests.test_bench import RIG

SYNC_CASES = [
    {
        "name": "default source stages ../core and runs build-local.sh with PGO=1 on server",
        "argv": ["sync"],
        "expected_src": Path("../core"),
        "expected_cmd": "FRAME_POINTERS=0 PGO=1 bash bench-rig/box/build-local.sh",
        "ssh_result": "built\n",
        "status": 0,
        "stdout": "built\n",
        "stderr": "",
    },
    {
        "name": "custom --src, --frame-pointers, and --pgo 0 forward to build-local.sh",
        "argv": ["sync", "--src", "/tmp/rapira-core", "--frame-pointers", "1", "--pgo", "0"],
        "expected_src": Path("/tmp/rapira-core"),
        "expected_cmd": "FRAME_POINTERS=1 PGO=0 bash bench-rig/box/build-local.sh",
        "ssh_result": "ok\n",
        "status": 0,
        "stdout": "ok\n",
        "stderr": "",
    },
    {
        "name": "remote build failure exits 1 with stderr diagnostic",
        "argv": ["sync"],
        "expected_src": Path("../core"),
        "expected_cmd": "FRAME_POINTERS=0 PGO=1 bash bench-rig/box/build-local.sh",
        "ssh_result": SshError("server: exit 1: build failed"),
        "status": 1,
        "stdout": "",
        "stderr": "ERROR: server: exit 1: build failed\n",
    },
]

SYNC_REJECT_CASES = [
    {
        "name": "PGO_PROFILE with PGO=0 fails before staging",
        "argv": ["sync", "--pgo", "0", "--pgo-profile", "merged.profdata"],
        "stderr": "PGO_PROFILE cannot be set when PGO=0",
    },
    {
        "name": "missing PGO_PROFILE fails before staging",
        "argv": ["sync", "--pgo-profile", "/nonexistent/merged.profdata"],
        "stderr": "does not exist",
    },
]


class SyncTest(unittest.TestCase):
    def test_sync_stages_and_builds_on_server(self):
        for case in SYNC_CASES:
            with self.subTest(name=case["name"]):
                effect = case["ssh_result"] if isinstance(case["ssh_result"], Exception) else None
                stdout = io.StringIO()
                stderr = io.StringIO()
                with mock.patch("rig.__main__.from_terraform", return_value=RIG), \
                        mock.patch("rig.__main__.ssh.stage_tree") as stage_tree, \
                        mock.patch("rig.__main__.ssh.stage_dir") as stage_dir, \
                        mock.patch("rig.__main__.ssh.run", return_value=case["ssh_result"], side_effect=effect) as ssh_run, \
                        contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    status = main(case["argv"])
                self.assertEqual(status, case["status"])
                self.assertEqual(stdout.getvalue(), case["stdout"])
                self.assertEqual(stderr.getvalue(), case["stderr"])
                stage_tree.assert_called_once_with([RIG.server])
                stage_dir.assert_called_once_with(case["expected_src"], RIG.server, "core-sync")
                ssh_run.assert_called_once_with(RIG.server, case["expected_cmd"])

    def test_sync_stages_local_pgo_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / "merged.profdata"
            prof.write_bytes(b"local-profdata")
            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch("rig.__main__.from_terraform", return_value=RIG), \
                    mock.patch("rig.__main__.ssh.stage_tree") as stage_tree, \
                    mock.patch("rig.__main__.ssh.stage_dir") as stage_dir, \
                    mock.patch("rig.__main__.stage_pgo_profile", return_value="pgo-profile/merged.profdata") as stage_pgo, \
                    mock.patch("rig.__main__.ssh.run", return_value="built\n") as ssh_run, \
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                status = main(["sync", "--pgo-profile", str(prof)])
            self.assertEqual(status, 0)
            self.assertEqual(stdout.getvalue(), "built\n")
            self.assertEqual(stderr.getvalue(), "")
            stage_tree.assert_called_once_with([RIG.server])
            stage_dir.assert_called_once_with(Path("../core"), RIG.server, "core-sync")
            stage_pgo.assert_called_once_with(RIG.server, prof)
            ssh_run.assert_called_once_with(
                RIG.server,
                "FRAME_POINTERS=0 PGO=1 PGO_PROFILE=pgo-profile/merged.profdata bash bench-rig/box/build-local.sh",
            )

    def test_sync_rejects_invalid_pgo_flags_before_staging(self):
        for case in SYNC_REJECT_CASES:
            with self.subTest(name=case["name"]):
                stderr = io.StringIO()
                with mock.patch("rig.__main__.from_terraform") as from_tf, \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                    status = main(case["argv"])
                self.assertEqual(status, 1)
                self.assertIn(case["stderr"], stderr.getvalue())
                from_tf.assert_not_called()
