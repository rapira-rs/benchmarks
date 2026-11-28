"""Tests of `python3 -m rig sync`: staging the local core tree and building on the server."""

import contextlib
import io
import unittest
from pathlib import Path
from unittest import mock

from rig.__main__ import main
from rig.ssh import SshError
from tests.test_bench import RIG

SYNC_CASES = [
    {
        "name": "default source stages ../core and runs build-local.sh on server",
        "argv": ["sync"],
        "expected_src": Path("../core"),
        "ssh_result": "built\n",
        "status": 0,
        "stdout": "built\n",
        "stderr": "",
    },
    {
        "name": "custom --src stages that path on server",
        "argv": ["sync", "--src", "/tmp/rapira-core"],
        "expected_src": Path("/tmp/rapira-core"),
        "ssh_result": "ok\n",
        "status": 0,
        "stdout": "ok\n",
        "stderr": "",
    },
    {
        "name": "remote build failure exits 1 with stderr diagnostic",
        "argv": ["sync"],
        "expected_src": Path("../core"),
        "ssh_result": SshError("server: exit 1: build failed"),
        "status": 1,
        "stdout": "",
        "stderr": "ERROR: server: exit 1: build failed\n",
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
                ssh_run.assert_called_once_with(RIG.server, "bash bench-rig/box/build-local.sh")
