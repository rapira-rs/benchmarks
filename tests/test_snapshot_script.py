"""Tests for box/snapshot.sh on the local machine, with a fake ip and a fake ethtool."""

import os
import socket
import subprocess
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT = ROOT / "box" / "snapshot.sh"

ROUTE = "default via 10.164.0.1 dev ens3 proto dhcp src 10.164.0.9 metric 100"

# ethtool -S output of a GCE gVNIC (gve) device, trimmed. Only aggregate counters whose name
# matches dropped or alloc_fail become nic lines; per-queue [N] counters are excluded.
ETHTOOL_STATS = textwrap.dedent("""\
    NIC statistics:
         rx_packets: 123456
         tx_packets: 123456
         rx_dropped: 0
         tx_dropped: 12
         rx_desc_err_dropped_pkt: 3
         rx_skb_alloc_fail: 0
         rx_buf_alloc_fail: 1
         rx_dropped_pkt[0]: 0
         rx_skb_alloc_fail[0]: 0
         tx_wake[0]: 5170
    """)

NIC_LINES = [
    "nic rx_dropped 0",
    "nic tx_dropped 12",
    "nic rx_desc_err_dropped_pkt 3",
    "nic rx_skb_alloc_fail 0",
    "nic rx_buf_alloc_fail 1",
]

# The fake ip prints FAKE_ROUTE. The fake ethtool prints the stats only for "-S ens3".
FAKE_IP = textwrap.dedent("""\
    #!/usr/bin/env bash
    if [ -n "$FAKE_ROUTE" ]; then echo "$FAKE_ROUTE"; fi
    """)
FAKE_ETHTOOL = textwrap.dedent("""\
    #!/usr/bin/env bash
    if [ "$1" != -S ] || [ "$2" != ens3 ]; then echo "fake ethtool: unexpected $*" >&2; exit 1; fi
    cat "$FAKE_STATS"
    """)

SHAPE_CASES = [
    {"name": "server snapshot with a port", "route": ROUTE, "port": True, "nic": NIC_LINES, "conns": True},
    {"name": "loader snapshot without a port", "route": ROUTE, "port": False, "nic": NIC_LINES, "conns": False},
    {"name": "no default route gives no nic lines", "route": "", "port": False, "nic": [], "conns": False},
]

# The counts are for the server side of one TCP connection on a fresh port.
# The side that closes first holds the TIME-WAIT state, so a server-side close
# moves the socket from established to time_wait.
CONNS_CASES = [
    {"name": "open connection is established", "server_closes_first": False, "conns": "conns 1 0"},
    {"name": "server close leaves time_wait", "server_closes_first": True, "conns": "conns 0 1"},
]


class SnapshotScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tmp = Path(self.tmp.name)
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        for name, text in (("ip", FAKE_IP), ("ethtool", FAKE_ETHTOOL)):
            path = bin_dir / name
            path.write_text(text)
            path.chmod(0o755)
        stats = tmp / "stats.txt"
        stats.write_text(ETHTOOL_STATS)
        self.env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", FAKE_STATS=str(stats))

    def snapshot(self, route, port):
        args = ["bash", str(SNAPSHOT)]
        if port is not None:
            args.append(str(port))
        proc = subprocess.run(args, env=dict(self.env, FAKE_ROUTE=route), capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.splitlines()

    def test_line_shapes(self):
        for case in SHAPE_CASES:
            with self.subTest(name=case["name"]):
                lines = self.snapshot(case["route"], 18080 if case["port"] else None)
                cpu = lines[0].split()
                self.assertEqual(cpu[0], "cpu")
                self.assertEqual(len(cpu), 3)
                busy, total = int(cpu[1]), int(cpu[2])
                self.assertLessEqual(busy, total)
                self.assertGreater(total, 0)
                self.assertEqual([line for line in lines if line.startswith("nic ")], case["nic"])
                conns = [line for line in lines if line.startswith("conns ")]
                self.assertEqual(len(conns), 1 if case["conns"] else 0)
                self.assertEqual(len(lines), 1 + len(case["nic"]) + len(conns))

    def test_conns_counts(self):
        for case in CONNS_CASES:
            with self.subTest(name=case["name"]):
                with socket.create_server(("127.0.0.1", 0)) as listener:
                    port = listener.getsockname()[1]
                    client = socket.create_connection(("127.0.0.1", port))
                    accepted, _ = listener.accept()
                    if case["server_closes_first"]:
                        accepted.close()
                        self.assertEqual(client.recv(1), b"")
                        client.close()
                        time.sleep(0.2)
                    lines = self.snapshot("", port)
                    if not case["server_closes_first"]:
                        accepted.close()
                        client.close()
                self.assertEqual(lines[-1], case["conns"])

    def test_window_mode_prints_begin_and_end_sections(self):
        cases = [
            {"name": "server window with port", "port": 18080, "has_conns": True},
            {"name": "loader window without port", "port": None, "has_conns": False},
        ]
        for case in cases:
            with self.subTest(name=case["name"]):
                now = time.time()
                begin = f"{now + 0.1:.3f}"
                end = f"{now + 0.25:.3f}"
                args = ["bash", str(SNAPSHOT), "window", begin, end]
                if case["port"] is not None:
                    args.append(str(case["port"]))
                proc = subprocess.run(args, env=dict(self.env, FAKE_ROUTE=ROUTE), capture_output=True, text=True, timeout=30, check=False)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertGreaterEqual(time.time(), float(end))
                lines = proc.stdout.splitlines()
                self.assertEqual(lines[0], "# begin")
                self.assertIn("# end", lines)
                end_idx = lines.index("# end")
                before = lines[1:end_idx]
                after = lines[end_idx + 1:]
                for section in (before, after):
                    self.assertTrue(section[0].startswith("cpu "))
                    self.assertEqual([line for line in section if line.startswith("nic ")], NIC_LINES)
                    self.assertEqual(any(line.startswith("conns ") for line in section), case["has_conns"])


if __name__ == "__main__":
    unittest.main()
