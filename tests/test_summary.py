"""Tests of the paired-delta summary."""

import unittest

from rig.summary import summarize

HELLO = "hello-rapira-worker"
GRPC = "grpc-rapira"
SKEW = {"loader_skew": {"loader": "loader-1", "thread_ms": 4.5, "median_ms": 3.6}}


def rate_cell(round_no, build, p99, rss_kb, flags=None, target=HELLO, *, pss_kb=None, errors=None):
    """An ok rate cell with the numbers that the summary reads."""
    return {
        "key": f"r{round_no}-{build}-rate-{target}", "target": {"name": target}, "round": round_no,
        "build": build, "stage": "rate", "status": "ok", "flags": flags or {},
        "achieved_rps": 60000.0, "successful_rps": 60000.0,
        "errors": errors or {"connect": 0, "read": 0, "write": 0, "status": 0, "timeout": 0},
        "latency_us": {"p50": p99 / 2, "p99": p99}, "rss_kb": rss_kb,
        "pss_kb": rss_kb // 2 if pss_kb is None and rss_kb is not None else pss_kb,
    }


def cap_cell(round_no, build, achieved, flags=None, target=HELLO, *, successful=None, errors=None):
    """An ok capacity cell with the numbers that the summary reads."""
    return {
        "key": f"r{round_no}-{build}-cap-{target}", "target": {"name": target}, "round": round_no,
        "build": build, "stage": "cap", "status": "ok", "flags": flags or {},
        "achieved_rps": achieved, "successful_rps": achieved if successful is None else successful,
        "errors": errors or {"connect": 0, "read": 0, "write": 0, "status": 0, "timeout": 0},
        "latency_us": {"p50": 900000, "p99": 1800000}, "rss_kb": 102400, "pss_kb": 51200,
    }


def void_cell(round_no, build, stage, target=HELLO):
    """A void cell. A void cell has no numbers."""
    return {
        "key": f"r{round_no}-{build}-{stage}-{target}", "target": {"name": target}, "round": round_no,
        "build": build, "stage": stage, "status": "void", "reason": "server log: 1 warn or error lines",
        "flags": {}, "achieved_rps": None, "successful_rps": None, "errors": None,
        "latency_us": None, "rss_kb": None, "pss_kb": None,
    }


def entry(pairs, delta_pct, min_pct, max_pct, base, new, flags=()):
    return {"pairs": pairs, "delta_pct": delta_pct, "min_pct": min_pct, "max_pct": max_pct, "base": base, "new": new, "flags": list(flags)}


NULL = entry(0, None, None, None, None, None)

SUMMARY_CASES = [
    {
        # p99: the deltas are 100 * 100 / 1000 = +10.0, 100 * -100 / 2000 = -5.0 and 100 * 400 / 4000 = +10.0.
        # The median is 10.0, the band is -5.0 to 10.0. The base median of 1000, 2000, 4000 is 2000,
        # the new median of 1100, 1900, 4400 is 1900: the separate medians differ from the median delta.
        # rss: the deltas are 100 * 2048 / 102400 = 2.0, 0.0 and 100 * 2048 / 204800 = 1.0. The median is 1.0.
        # capacity: the deltas are 100 * 3000 / 100000 = 3.0, 100 * -1000 / 100000 = -1.0 and
        # 100 * 4000 / 200000 = 2.0. The median is 2.0. The base median is 100000, the new median 103000.
        # The flags are the sorted flag names of the cells of each stage kind.
        "name": "three pairs give the median delta and the band",
        "cells": [
            rate_cell(1, "base", 1000, 102400), rate_cell(1, "new", 1100, 104448),
            cap_cell(1, "base", 100000.0), cap_cell(1, "new", 103000.0, {"not_saturated": True}),
            rate_cell(2, "new", 1900, 102400, {"server_unsaturated": True}), rate_cell(2, "base", 2000, 102400),
            cap_cell(2, "new", 99000.0), cap_cell(2, "base", 100000.0),
            rate_cell(3, "base", 4000, 204800), rate_cell(3, "new", 4400, 206848),
            cap_cell(3, "base", 200000.0, {"loader_busy": 72}), cap_cell(3, "new", 204000.0),
        ],
        "summary": {HELLO: {
            "capacity": entry(3, 2.0, -1.0, 3.0, 100000.0, 103000.0, ["loader_busy", "not_saturated"]),
            "p99": entry(3, 10.0, -5.0, 10.0, 2000, 1900, ["server_unsaturated"]),
            "rss": entry(3, 1.0, 0.0, 2.0, 102400, 104448, ["server_unsaturated"]),
            "pss": entry(3, 1.0, 0.0, 2.0, 51200, 52224, ["server_unsaturated"]),
        }},
    },
    {
        # Round 2 lists the new cell first. The pair is by build, not by position: the round 2 delta is
        # 100 * (950 - 1000) / 1000 = -5.0. With round 1 at +10.0, the median of 2 deltas is their mean, 2.5.
        # The base median is 1000, the new median is (1100 + 950) / 2 = 1025.
        "name": "odd and even rounds pair by build",
        "cells": [
            rate_cell(1, "base", 1000, 102400), rate_cell(1, "new", 1100, 102400),
            rate_cell(2, "new", 950, 102400), rate_cell(2, "base", 1000, 102400),
        ],
        "summary": {HELLO: {
            "capacity": NULL,
            "p99": entry(2, 2.5, -5.0, 10.0, 1000, 1025.0),
            "rss": entry(2, 0.0, 0.0, 0.0, 102400, 102400),
            "pss": entry(2, 0.0, 0.0, 0.0, 51200, 51200),
        }},
    },
    {
        # The void base cell of round 2 drops the round 2 pair, and the flag of its new cell with it.
        # Rounds 1 and 3 give +10.0 and 100 * -100 / 2000 = -5.0, the median is 2.5.
        # The base median is (1000 + 2000) / 2 = 1500, the new median is (1100 + 1900) / 2 = 1500.
        "name": "a void cell drops its pair",
        "cells": [
            rate_cell(1, "base", 1000, 102400), rate_cell(1, "new", 1100, 102400),
            rate_cell(2, "new", 5000, 102400, {"generator_bound": True}), void_cell(2, "base", "rate"),
            rate_cell(3, "base", 2000, 102400), rate_cell(3, "new", 1900, 102400),
        ],
        "summary": {HELLO: {
            "capacity": NULL,
            "p99": entry(2, 2.5, -5.0, 10.0, 1500.0, 1500.0),
            "rss": entry(2, 0.0, 0.0, 0.0, 102400, 102400),
            "pss": entry(2, 0.0, 0.0, 0.0, 51200, 51200),
        }},
    },
    {
        # loader_skew on the new cell of round 1 and on the base cell of round 3 drops those pairs for p99:
        # only round 2 counts, 100 * -50 / 1000 = -5.0. rss keeps the 3 pairs: 100 * 2048 / 102400 = 2.0,
        # 0.0 and 0.0, the median is 0.0. The rss new median of 104448, 102400, 102400 is 102400.
        "name": "a loader_skew pair counts for rss and pss and not for p99",
        "cells": [
            rate_cell(1, "base", 1000, 102400), rate_cell(1, "new", 1100, 104448, SKEW),
            rate_cell(2, "new", 950, 102400), rate_cell(2, "base", 1000, 102400),
            rate_cell(3, "base", 3000, 102400, SKEW), rate_cell(3, "new", 3300, 102400),
        ],
        "summary": {HELLO: {
            "capacity": NULL,
            "p99": entry(1, -5.0, -5.0, -5.0, 1000, 950),
            "rss": entry(3, 0.0, 0.0, 2.0, 102400, 102400, ["loader_skew"]),
            "pss": entry(3, 0.0, 0.0, 2.0, 51200, 51200, ["loader_skew"]),
        }},
    },
    {
        # A base cell without its new cell is no pair.
        "name": "no pair gives null numbers",
        "cells": [rate_cell(1, "base", 1000, 102400), cap_cell(1, "base", 100000.0)],
        "summary": {HELLO: {"capacity": NULL, "p99": NULL, "rss": NULL, "pss": NULL}},
    },
    {
        # An empty h2load log gives zero requests and zero latency. RSS and PSS are still measured.
        "name": "empty base h2load cells exclude capacity and p99",
        "cells": [
            rate_cell(1, "base", 0, 102400, target=GRPC) | {"achieved_rps": 0.0, "successful_rps": 0.0},
            rate_cell(1, "new", 1000, 102400, target=GRPC),
            cap_cell(1, "base", 0.0, target=GRPC) | {"latency_us": {"p50": 0, "p99": 0}},
            cap_cell(1, "new", 100000.0, target=GRPC),
        ],
        "summary": {GRPC: {
            "capacity": NULL,
            "p99": NULL,
            "rss": entry(1, 0.0, 0.0, 0.0, 102400, 102400),
            "pss": entry(1, 0.0, 0.0, 0.0, 51200, 51200),
        }},
    },
    {
        # Capacity: 100 * (0 - 100000) / 100000 = -100. RSS and PSS: 100 * 2048 / 102400 = 2.
        "name": "empty new h2load cells give a capacity loss and no p99",
        "cells": [
            rate_cell(1, "base", 1000, 102400, target=GRPC),
            rate_cell(1, "new", 0, 104448, target=GRPC) | {"achieved_rps": 0.0, "successful_rps": 0.0},
            cap_cell(1, "base", 100000.0, target=GRPC),
            cap_cell(1, "new", 0.0, target=GRPC) | {"latency_us": {"p50": 0, "p99": 0}},
        ],
        "summary": {GRPC: {
            "capacity": entry(1, -100.0, -100.0, -100.0, 100000.0, 0.0),
            "p99": NULL,
            "rss": entry(1, 2.0, 2.0, 2.0, 102400, 104448),
            "pss": entry(1, 2.0, 2.0, 2.0, 51200, 52224),
        }},
    },
    {
        # Only round 2 counts: 100 * (110000 - 100000) / 100000 = 10.
        "name": "a zero capacity baseline excludes its pair and flags",
        "cells": [
            cap_cell(1, "base", 0.0, {"not_saturated": True}), cap_cell(1, "new", 100000.0),
            cap_cell(2, "base", 100000.0), cap_cell(2, "new", 110000.0, {"loader_busy": 72}),
        ],
        "summary": {HELLO: {
            "capacity": entry(1, 10.0, 10.0, 10.0, 100000.0, 110000.0, ["loader_busy"]),
            "p99": NULL,
            "rss": NULL,
            "pss": NULL,
        }},
    },
    {
        # wrk2 can count requests from warm-up with no measured latency sample. RSS and PSS still count.
        "name": "zero measured p99 excludes latency with a positive achieved rate",
        "cells": [rate_cell(1, "base", 1000, 102400), rate_cell(1, "new", 0, 102400)],
        "summary": {HELLO: {
            "capacity": NULL,
            "p99": NULL,
            "rss": entry(1, 0.0, 0.0, 0.0, 102400, 102400),
            "pss": entry(1, 0.0, 0.0, 0.0, 51200, 51200),
        }},
    },
    {
        # A zero RSS has no process sample. The p99 delta is 100 * (1100 - 1000) / 1000 = 10.
        "name": "zero base RSS excludes only RSS and PSS",
        "cells": [rate_cell(1, "base", 1000, 0), rate_cell(1, "new", 1100, 102400)],
        "summary": {HELLO: {
            "capacity": NULL,
            "p99": entry(1, 10.0, 10.0, 10.0, 1000, 1100),
            "rss": NULL,
            "pss": NULL,
        }},
    },
    {
        "name": "zero new RSS excludes only RSS and PSS",
        "cells": [rate_cell(1, "base", 1000, 102400), rate_cell(1, "new", 1100, 0)],
        "summary": {HELLO: {
            "capacity": NULL,
            "p99": entry(1, 10.0, 10.0, 10.0, 1000, 1100),
            "rss": NULL,
            "pss": NULL,
        }},
    },
    {
        "name": "null base values give no measure pairs",
        "cells": [
            rate_cell(1, "base", 1000, None) | {"latency_us": None}, rate_cell(1, "new", 1100, 102400),
            cap_cell(1, "base", None), cap_cell(1, "new", 100000.0),
        ],
        "summary": {HELLO: {"capacity": NULL, "p99": NULL, "rss": NULL, "pss": NULL}},
    },
    {
        "name": "null new values give no measure pairs",
        "cells": [
            rate_cell(1, "base", 1000, 102400), rate_cell(1, "new", 1100, None) | {"latency_us": {"p50": None, "p99": None}},
            cap_cell(1, "base", 100000.0), cap_cell(1, "new", None),
        ],
        "summary": {HELLO: {"capacity": NULL, "p99": NULL, "rss": NULL, "pss": NULL}},
    },
    {
        # Every base cell of grpc-rapira is void, so it has no pair. hello-rapira-worker has one pair per stage kind:
        # capacity 100 * 5000 / 100000 = 5.0, p99 100 * -100 / 1000 = -10.0, rss 0.0, pss 0.0.
        # The targets keep the order of their first cell.
        "name": "a target with every base cell void",
        "cells": [
            void_cell(1, "base", "rate", GRPC), rate_cell(1, "new", 2000, 204800, target=GRPC),
            void_cell(1, "base", "cap", GRPC), cap_cell(1, "new", 50000.0, target=GRPC),
            rate_cell(1, "base", 1000, 102400), rate_cell(1, "new", 900, 102400),
            cap_cell(1, "base", 100000.0), cap_cell(1, "new", 105000.0),
        ],
        "summary": {
            GRPC: {"capacity": NULL, "p99": NULL, "rss": NULL, "pss": NULL},
            HELLO: {
                "capacity": entry(1, 5.0, 5.0, 5.0, 100000.0, 105000.0),
                "p99": entry(1, -10.0, -10.0, -10.0, 1000, 900),
                "rss": entry(1, 0.0, 0.0, 0.0, 102400, 102400),
                "pss": entry(1, 0.0, 0.0, 0.0, 51200, 51200),
            },
        },
    },
    {
        # Capacity uses successful_rps, not achieved_rps: 100 * (50000 - 100000) / 100000 = -50.0.
        "name": "capacity uses successful_rps instead of achieved_rps",
        "cells": [
            cap_cell(1, "base", 100000.0, successful=100000.0),
            cap_cell(1, "new", 200000.0, successful=50000.0),
        ],
        "summary": {HELLO: {
            "capacity": entry(1, -50.0, -50.0, -50.0, 100000.0, 50000.0),
            "p99": NULL,
            "rss": NULL,
            "pss": NULL,
        }},
    },
    {
        # Exact 1/1000 boundary (1 status error in 1000 requests) is counted.
        "name": "cap status error at exact 0.1 percent counts",
        "cells": [
            cap_cell(1, "base", 1000.0, successful=1000.0),
            {**cap_cell(1, "new", 1000.0, successful=999.0, errors={"connect": 0, "read": 0, "write": 0, "status": 1, "timeout": 0}), "loaders": [{"requests": 1000}]},
        ],
        "summary": {HELLO: {"capacity": entry(1, -0.1, -0.1, -0.1, 1000.0, 999.0), "p99": NULL, "rss": NULL, "pss": NULL}},
    },
    {
        # 1001 status errors in 1000000 requests exceeds 1/1000 and is excluded.
        "name": "cap status error just above 0.1 percent is excluded",
        "cells": [
            cap_cell(1, "base", 1000.0, successful=1000.0),
            {**cap_cell(1, "new", 1000.0, successful=998.999, errors={"connect": 0, "read": 0, "write": 0, "status": 1001, "timeout": 0}), "loaders": [{"requests": 1000000}]},
        ],
        "summary": {HELLO: {"capacity": NULL, "p99": NULL, "rss": NULL, "pss": NULL}},
    },
    {
        # Without loaders, achieved=300.0 and successful=299.7 is exact 1/1000 (float 300.0-299.7 drifts above 0.3).
        "name": "cap status error fallback at exact 0.1 percent counts without float drift",
        "cells": [
            cap_cell(1, "base", 299.7, successful=299.7),
            cap_cell(1, "new", 300.0, successful=299.7, errors={"connect": 0, "read": 0, "write": 0, "status": 1, "timeout": 0}),
        ],
        "summary": {HELLO: {"capacity": entry(1, 0.0, 0.0, 0.0, 299.7, 299.7), "p99": NULL, "rss": NULL, "pss": NULL}},
    },
    {
        # Without loaders, achieved=300.0 and successful=299.699 exceeds 1/1000 and is excluded.
        "name": "cap status error fallback just above 0.1 percent is excluded",
        "cells": [
            cap_cell(1, "base", 299.7, successful=299.7),
            cap_cell(1, "new", 300.0, successful=299.699, errors={"connect": 0, "read": 0, "write": 0, "status": 1, "timeout": 0}),
        ],
        "summary": {HELLO: {"capacity": NULL, "p99": NULL, "rss": NULL, "pss": NULL}},
    },
    {
        # Transport errors (connect, read, write, timeout) exclude the pair.
        "name": "transport errors exclude the pair",
        "cells": [
            cap_cell(1, "base", 100000.0),
            cap_cell(1, "new", 120000.0, errors={"connect": 0, "read": 5, "write": 0, "status": 0, "timeout": 0}),
        ],
        "summary": {HELLO: {"capacity": NULL, "p99": NULL, "rss": NULL, "pss": NULL}},
    },
    {
        # A rate cell with status errors is excluded from p99, rss, and pss.
        "name": "rate status errors exclude the pair",
        "cells": [
            rate_cell(1, "base", 1000, 102400),
            rate_cell(1, "new", 900, 102400, errors={"connect": 0, "read": 0, "write": 0, "status": 1, "timeout": 0}),
        ],
        "summary": {HELLO: {"capacity": NULL, "p99": NULL, "rss": NULL, "pss": NULL}},
    },
]


class TestSummarize(unittest.TestCase):
    def test_summarize(self):
        for case in SUMMARY_CASES:
            with self.subTest(name=case["name"]):
                summary = summarize(case["cells"])
                self.assertEqual(summary, case["summary"])
                self.assertEqual(list(summary), list(case["summary"]))


if __name__ == "__main__":
    unittest.main()
