"""Tests of the snapshot parser and the flag and void rules."""

import unittest

from rig.flags import (
    Snapshot,
    cell_flags,
    cpu_pct,
    ena_delta,
    keepalive_flag,
    parse_snapshot,
    skew_flag,
    split_window_snapshot,
    stage_flags,
    stage_void,
)

PARSE_CASES = [
    {
        "name": "server snapshot with two ena counters and conns",
        "text": "cpu 1000 4000\nena bw_in_allowance_exceeded 0\nena pps_allowance_exceeded 12\nconns 256 40\n",
        "cpu": (1000, 4000),
        "ena": {"bw_in_allowance_exceeded": 0, "pps_allowance_exceeded": 12},
        "conns": (256, 40),
    },
    {
        "name": "loader snapshot without conns",
        "text": "cpu 500 2000\nena bw_out_allowance_exceeded 3\n",
        "cpu": (500, 2000),
        "ena": {"bw_out_allowance_exceeded": 3},
        "conns": None,
    },
    {
        "name": "box without ena counters",
        "text": "cpu 7 9\nconns 0 0\n",
        "cpu": (7, 9),
        "ena": {},
        "conns": (0, 0),
    },
    {
        "name": "blank lines are ignored",
        "text": "\ncpu 7 9\n\nconns 1 2\n",
        "cpu": (7, 9),
        "ena": {},
        "conns": (1, 2),
    },
]

PARSE_ERROR_CASES = [
    {"name": "missing cpu line", "text": "conns 0 0\n", "message": "cpu"},
    {"name": "empty snapshot", "text": "", "message": "cpu"},
]

CPU_CASES = [
    # (190 - 100) busy ticks over (300 - 200) total ticks is 90 percent.
    {"name": "busy 90 of 100 ticks", "before": (100, 200), "after": (190, 300), "pct": 90},
    {"name": "idle window", "before": (100, 200), "after": (100, 300), "pct": 0},
    # 849 of 1000 is 84.9 percent; integer division drops the fraction.
    {"name": "drops fractional percent", "before": (0, 0), "after": (849, 1000), "pct": 84},
]

ENA_CASES = [
    {
        "name": "only the changed counter",
        "before": {"bw_in_allowance_exceeded": 0, "pps_allowance_exceeded": 12},
        "after": {"bw_in_allowance_exceeded": 0, "pps_allowance_exceeded": 958},
        "delta": {"pps_allowance_exceeded": 946},
    },
    {
        "name": "no change",
        "before": {"bw_in_allowance_exceeded": 4},
        "after": {"bw_in_allowance_exceeded": 4},
        "delta": {},
    },
    {
        "name": "counter absent before counts from zero",
        "before": {},
        "after": {"conntrack_allowance_exceeded": 7},
        "delta": {"conntrack_allowance_exceeded": 7},
    },
    {
        "name": "counter reset (negative delta) is ignored",
        "before": {"pps_allowance_exceeded": 10},
        "after": {"pps_allowance_exceeded": 2},
        "delta": {},
    },
]

STAGE_FLAG_CASES = [
    {
        "name": "a rate stage that held has no flags",
        "stage": "rate",
        "server_busy": 50,
        "loader_busy": {"loader-1": 60},
        "held": True,
        "flags": {},
    },
    {
        # 85 is at GENERATOR_BUSY and above LOADER_BUSY.
        "name": "rate: loader at 85 and server at 89 is generator bound",
        "stage": "rate",
        "server_busy": 89,
        "loader_busy": {"loader-1": 40, "loader-2": 85},
        "held": False,
        "flags": {"generator_bound": True, "loader_busy": 85},
    },
    {
        "name": "rate: loader above 85 and server at 89 is generator bound",
        "stage": "rate",
        "server_busy": 89,
        "loader_busy": {"loader-1": 97, "loader-2": 40},
        "held": False,
        "flags": {"generator_bound": True, "loader_busy": 97},
    },
    {
        "name": "rate: server at 90 with a loader at 85 has only loader_busy",
        "stage": "rate",
        "server_busy": 90,
        "loader_busy": {"loader-1": 85},
        "held": False,
        "flags": {"loader_busy": 85},
    },
    {
        "name": "rate: server above 90 with idle loaders has no flags",
        "stage": "rate",
        "server_busy": 99,
        "loader_busy": {"loader-1": 10},
        "held": False,
        "flags": {},
    },
    {
        # 84 is under GENERATOR_BUSY and above LOADER_BUSY.
        "name": "rate: server at 89 and every loader at 84 is server unsaturated",
        "stage": "rate",
        "server_busy": 89,
        "loader_busy": {"loader-1": 84, "loader-2": 84},
        "held": False,
        "flags": {"server_unsaturated": True, "loader_busy": 84},
    },
    {
        # 70 is at LOADER_BUSY, not above it.
        "name": "rate: a loader at 70 has no flags",
        "stage": "rate",
        "server_busy": 50,
        "loader_busy": {"loader-1": 70, "loader-2": 40},
        "held": True,
        "flags": {},
    },
    {
        "name": "rate: a loader at 71 flags loader_busy with the busiest loader",
        "stage": "rate",
        "server_busy": 50,
        "loader_busy": {"loader-1": 40, "loader-2": 71},
        "held": True,
        "flags": {"loader_busy": 71},
    },
    {
        "name": "cap: a stage that held is not saturated",
        "stage": "cap",
        "server_busy": 25,
        "loader_busy": {"loader-1": 60, "loader-2": 60},
        "held": True,
        "flags": {"not_saturated": True},
    },
    {
        "name": "cap: a held stage with a loader at 80 is not saturated and loader busy",
        "stage": "cap",
        "server_busy": 25,
        "loader_busy": {"loader-1": 80, "loader-2": 60},
        "held": True,
        "flags": {"not_saturated": True, "loader_busy": 80},
    },
    {
        # A capacity stage is expected not to hold. The rate rules do not apply to it.
        "name": "cap: a stage that did not hold with the server at 25 is not server unsaturated",
        "stage": "cap",
        "server_busy": 25,
        "loader_busy": {"loader-1": 60, "loader-2": 60},
        "held": False,
        "flags": {},
    },
    {
        "name": "cap: a loader at 70 has no flags",
        "stage": "cap",
        "server_busy": 25,
        "loader_busy": {"loader-1": 70, "loader-2": 60},
        "held": False,
        "flags": {},
    },
    {
        "name": "cap: a loader at 71 flags loader_busy",
        "stage": "cap",
        "server_busy": 25,
        "loader_busy": {"loader-1": 60, "loader-2": 71},
        "held": False,
        "flags": {"loader_busy": 71},
    },
    {
        "name": "cap: a loader at 90 with the server at 89 is not generator bound",
        "stage": "cap",
        "server_busy": 89,
        "loader_busy": {"loader-1": 90},
        "held": False,
        "flags": {"loader_busy": 90},
    },
]

SKEW_CASES = [
    {
        # The means of the real run in tests/test_merge.py. The largest ratio is 3.699 over 3.617 on loader-1, about 2%.
        "name": "even threads have no flag",
        "calibration_ms": {"loader-1": [3.639, 3.617, 3.699, 3.581], "loader-2": [3.753, 3.712, 3.672, 3.668]},
        "flags": {},
    },
    {
        # The median of the others is 3.6, and 3.6 x 1.15 = 4.14.
        "name": "a thread exactly 15% above the median of the others has no flag",
        "calibration_ms": {"loader-1": [3.6, 3.6, 3.6, 4.14]},
        "flags": {},
    },
    {
        "name": "a thread 1 us above 15% flags the loader",
        "calibration_ms": {"loader-1": [3.6, 3.6, 3.6, 4.141]},
        "flags": {"loader_skew": {"loader": "loader-1", "thread_ms": 4.141, "median_ms": 3.6}},
    },
    {
        # The other-thread median is (699 + 701) / 2 = 700 us. The boundary is 805 us.
        "name": "an even other-thread count preserves the exact boundary",
        "calibration_ms": {"loader-1": [0.699, 0.701, 0.805]},
        "flags": {},
    },
    {
        # (690 + 691) / 2 = 690.5 us. The boundary is 690.5 x 115 / 100 = 794.075 us.
        "name": "an even median keeps the half microsecond below the boundary",
        "calibration_ms": {"loader-1": [0.690, 0.691, 0.794]},
        "flags": {},
    },
    {
        # (700 + 701) / 2 = 700.5 us. The boundary is 700.5 x 115 / 100 = 805.575 us.
        "name": "an even median keeps the half microsecond above the boundary",
        "calibration_ms": {"loader-1": [0.700, 0.701, 0.806]},
        "flags": {"loader_skew": {"loader": "loader-1", "thread_ms": 0.806, "median_ms": 0.7005}},
    },
    {
        # For 4.0 the others are 3.0 and 3.4, with the median 3.2, and 3.2 x 1.15 = 3.68.
        # For 3.0 and 3.4 the medians of the others are 3.7 and 3.5.
        "name": "the median of an even count of other threads",
        "calibration_ms": {"loader-1": [3.0, 3.4, 4.0]},
        "flags": {"loader_skew": {"loader": "loader-1", "thread_ms": 4.0, "median_ms": 3.2}},
    },
    {
        "name": "a loader with one thread has no flag",
        "calibration_ms": {"loader-1": [9.0]},
        "flags": {},
    },
    {
        "name": "h2load loaders have no calibration and no flag",
        "calibration_ms": {"loader-1": [], "loader-2": []},
        "flags": {},
    },
    {
        # 4.5 is above 3.6 x 1.15 = 4.14.
        "name": "two loaders where only the second skews",
        "calibration_ms": {"loader-1": [3.6, 3.6, 3.6, 3.6], "loader-2": [3.6, 4.5, 3.6, 3.6]},
        "flags": {"loader_skew": {"loader": "loader-2", "thread_ms": 4.5, "median_ms": 3.6}},
    },
    {
        # 4.5 and 4.8 are both above 3.6 x 1.15 = 4.14. The first thread in output order wins.
        "name": "the first skewed thread of a loader wins",
        "calibration_ms": {"loader-1": [3.6, 4.5, 3.6, 4.8]},
        "flags": {"loader_skew": {"loader": "loader-1", "thread_ms": 4.5, "median_ms": 3.6}},
    },
]

VOID_CASES = [
    {
        "name": "no loader was shaped",
        "loader_ena": {"loader-1": {}, "loader-2": {}},
        "reason": None,
    },
    {
        "name": "shaped loader names its counter and delta",
        "loader_ena": {"loader-1": {}, "loader-2": {"bw_out_allowance_exceeded": 12}},
        "reason": "loader loader-2 throttled: bw_out_allowance_exceeded=12",
    },
    {
        "name": "two shaped loaders report the first in loader order",
        "loader_ena": {"loader-1": {"pps_allowance_exceeded": 9}, "loader-3": {"pps_allowance_exceeded": 5}},
        "reason": "loader loader-1 throttled: pps_allowance_exceeded=9",
    },
]

KEEPALIVE_CASES = [
    {"name": "growth under the connections", "before": (256, 100), "after": (256, 200), "connections": 256, "flags": {}},
    # 356 - 100 = 256 new TIME-WAIT sockets, equal to the connection count.
    {"name": "growth equal to the connections", "before": (256, 100), "after": (256, 356), "connections": 256, "flags": {}},
    {
        "name": "growth one above the connections",
        "before": (256, 100),
        "after": (256, 357),
        "connections": 256,
        "flags": {"keepalive_broken": {"time_wait_delta": 257, "connections": 256}},
    },
]

CELL_FLAG_CASES = [
    {"name": "stable cell", "pids_before": [11, 12, 13], "pids_after": [11, 12, 13], "log_before": 100, "log_after": 200, "flags": {}},
    {"name": "reordered pid list is not churn", "pids_before": [13, 11, 12], "pids_after": [12, 13, 11], "log_before": 0, "log_after": 0, "flags": {}},
    {"name": "replaced pid is churn", "pids_before": [11, 12, 13], "pids_after": [11, 12, 14], "log_before": 0, "log_after": 0, "flags": {"worker_churn": True}},
    {"name": "lost worker is churn", "pids_before": [11, 12, 13], "pids_after": [11, 12], "log_before": 0, "log_after": 0, "flags": {"worker_churn": True}},
    # 65536 bytes is 64 KiB: at the limit, not above it.
    {"name": "growth at 65536 bytes", "pids_before": [11], "pids_after": [11], "log_before": 1000, "log_after": 66536, "flags": {}},
    {"name": "growth at 65537 bytes", "pids_before": [11], "pids_after": [11], "log_before": 1000, "log_after": 66537, "flags": {"log_growth": 65537}},
    {
        "name": "churn and growth together",
        "pids_before": [11, 12],
        "pids_after": [11, 15],
        "log_before": 1000,
        "log_after": 71000,
        "flags": {"worker_churn": True, "log_growth": 70000},
    },
]


class TestFlags(unittest.TestCase):
    def test_parse_snapshot(self):
        for case in PARSE_CASES:
            with self.subTest(name=case["name"]):
                snap = parse_snapshot(case["text"])
                self.assertEqual(snap, Snapshot(cpu=case["cpu"], ena=case["ena"], conns=case["conns"]))

    def test_parse_snapshot_invalid(self):
        for case in PARSE_ERROR_CASES:
            with self.subTest(name=case["name"]), self.assertRaisesRegex(ValueError, case["message"]):
                parse_snapshot(case["text"])

    def test_split_window_snapshot(self):
        cases = [
            {
                "name": "valid begin and end sections",
                "text": "# begin\ncpu 10 20\nconns 5 0\n# end\ncpu 30 60\nconns 5 1\n",
                "expected": ("cpu 10 20\nconns 5 0", "cpu 30 60\nconns 5 1"),
                "error": None,
            },
            {
                "name": "missing begin marker",
                "text": "cpu 10 20\n# end\ncpu 30 60\n",
                "expected": None,
                "error": "begin",
            },
            {
                "name": "missing end marker",
                "text": "# begin\ncpu 10 20\n",
                "expected": None,
                "error": "end",
            },
        ]
        for case in cases:
            with self.subTest(name=case["name"]):
                if case["error"]:
                    with self.assertRaisesRegex(ValueError, case["error"]):
                        split_window_snapshot(case["text"])
                else:
                    self.assertEqual(split_window_snapshot(case["text"]), case["expected"])

    def test_cpu_pct(self):
        for case in CPU_CASES:
            with self.subTest(name=case["name"]):
                before = Snapshot(cpu=case["before"], ena={}, conns=None)
                after = Snapshot(cpu=case["after"], ena={}, conns=None)
                self.assertEqual(cpu_pct(before, after), case["pct"])

    def test_cpu_pct_zero_window_raises(self):
        snap = Snapshot(cpu=(10, 20), ena={}, conns=None)
        with self.assertRaisesRegex(ValueError, "cpu"):
            cpu_pct(snap, snap)

    def test_keepalive_missing_conns_raises(self):
        snap = Snapshot(cpu=(0, 0), ena={}, conns=None)
        with self.assertRaisesRegex(ValueError, "conns"):
            keepalive_flag(snap, snap, 100)

    def test_ena_delta(self):
        for case in ENA_CASES:
            with self.subTest(name=case["name"]):
                before = Snapshot(cpu=(0, 0), ena=case["before"], conns=None)
                after = Snapshot(cpu=(0, 0), ena=case["after"], conns=None)
                self.assertEqual(ena_delta(before, after), case["delta"])

    def test_stage_flags(self):
        for case in STAGE_FLAG_CASES:
            with self.subTest(name=case["name"]):
                got = stage_flags(case["stage"], case["server_busy"], case["loader_busy"], case["held"])
                self.assertEqual(got, case["flags"])

    def test_skew_flag(self):
        for case in SKEW_CASES:
            with self.subTest(name=case["name"]):
                self.assertEqual(skew_flag(case["calibration_ms"]), case["flags"])

    def test_stage_void(self):
        for case in VOID_CASES:
            with self.subTest(name=case["name"]):
                self.assertEqual(stage_void(case["loader_ena"]), case["reason"])

    def test_keepalive_flag(self):
        for case in KEEPALIVE_CASES:
            with self.subTest(name=case["name"]):
                before = Snapshot(cpu=(0, 0), ena={}, conns=case["before"])
                after = Snapshot(cpu=(0, 0), ena={}, conns=case["after"])
                self.assertEqual(keepalive_flag(before, after, case["connections"]), case["flags"])

    def test_cell_flags(self):
        for case in CELL_FLAG_CASES:
            with self.subTest(name=case["name"]):
                got = cell_flags(case["pids_before"], case["pids_after"], case["log_before"], case["log_after"])
                self.assertEqual(got, case["flags"])


if __name__ == "__main__":
    unittest.main()
