"""Tests of publishing a run file into a gh-pages checkout and building data/board.json."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from rig.__main__ import main
from rig.publish import BOARD_SCHEMA, INDEX_SCHEMA, board_entry, publish, rebuild_board

SUMMARY = {
    "hello-rapira-worker": {
        "capacity": {"pairs": 3, "delta_pct": 2.0, "min_pct": 1.0, "max_pct": 3.0, "base": 100000.0, "new": 102000.0, "flags": []},
        "p99": {"pairs": 3, "delta_pct": -1.0, "min_pct": -2.0, "max_pct": 0.0, "base": 1000.0, "new": 990.0, "flags": []},
        "rss": {"pairs": 3, "delta_pct": 0.0, "min_pct": 0.0, "max_pct": 0.0, "base": 204800.0, "new": 204800.0, "flags": []},
        "pss": {"pairs": 3, "delta_pct": 0.0, "min_pct": 0.0, "max_pct": 0.0, "base": 102400.0, "new": 102400.0, "flags": []},
    }
}


def run_doc(run_id, started, status="complete", pr=None, *, smoke=False, schema="rapira-bench-run/4", sha="0a1b2c3d4e5f"):
    return {
        "schema": schema,
        "id": run_id,
        "suite": {"name": "ci", "file_sha256": "ab" * 32, "rounds": 3},
        "smoke": smoke,
        "started": started,
        "rig": {"server_type": "c3d-highcpu-16"},
        "rapira": {"ref": "nightly", "sha": sha, "version": "0.9.0", "build": "nightly", "pr": pr},
        "base": {"ref": "cache", "sha": "ac56141e2f3a", "version": "0.8.1", "build": "cache"},
        "servers": {"php": "PHP 8.5.13"},
        "apps": {"apps/hello/worker.php": "cd" * 32},
        "loaders": [{"name": "loader-1"}],
        "plan": ["r1-base-rate-hello-rapira-worker"],
        "cells": [{"key": "r1-base-rate-hello-rapira-worker", "status": "ok"}],
        "status": status,
        "reasons": [],
        "summary": SUMMARY,
    }


def entry(run_id, started, status="complete", pr=None, *, smoke=False, schema="rapira-bench-run/4", sha="0a1b2c3d4e5f"):
    """The index entry of `run_doc(run_id, started, status, pr)`."""
    return {
        "id": run_id,
        "schema": schema,
        "started": started,
        "suite": "ci",
        "rapira_sha": sha,
        "base_sha": "ac56141e2f3a",
        "rapira_version": "0.9.0",
        "status": status,
        "smoke": smoke,
        "pr": pr,
    }


def old_entry(run_id, started):
    """An index entry of a schema 2 run. It has no schema and no base_sha."""
    return {
        "id": run_id,
        "started": started,
        "suite": "ci",
        "rapira_sha": "73b9d30a1b2c",
        "rapira_version": "0.8.0",
        "status": "complete",
        "smoke": False,
        "pr": None,
    }


PR = {"number": 59, "url": "https://github.com/rapira-rs/rapira/pull/59", "title": "Faster hello"}
RUN = run_doc("20260925T120000Z-ci-0a1b2c3", "2026-09-25T12:00:00Z", pr=PR)

CASES = [
    {
        "name": "no index yet",
        "index": None,
        "run": RUN,
        "runs": [entry("20260925T120000Z-ci-0a1b2c3", "2026-09-25T12:00:00Z", pr=59)],
        "board_ids": ["20260925T120000Z-ci-0a1b2c3"],
    },
    {
        "name": "new run sorts by start time",
        "index": {"schema": INDEX_SCHEMA, "runs": [
            entry("20260924T120000Z-ci-1111111", "2026-09-24T12:00:00Z"),
            entry("20260926T120000Z-ci-2222222", "2026-09-26T12:00:00Z"),
        ]},
        "run": RUN,
        "runs": [
            entry("20260924T120000Z-ci-1111111", "2026-09-24T12:00:00Z"),
            entry("20260925T120000Z-ci-0a1b2c3", "2026-09-25T12:00:00Z", pr=59),
            entry("20260926T120000Z-ci-2222222", "2026-09-26T12:00:00Z"),
        ],
        "board_ids": ["20260925T120000Z-ci-0a1b2c3"],
    },
    {
        # Entries of schema 2 runs stay unchanged next to the schema 4 entry.
        "name": "old entries without a schema stay",
        "index": {"schema": INDEX_SCHEMA, "runs": [
            old_entry("20260923T120000Z-ci-73b9d30", "2026-09-23T12:00:00Z"),
        ]},
        "run": RUN,
        "runs": [
            old_entry("20260923T120000Z-ci-73b9d30", "2026-09-23T12:00:00Z"),
            entry("20260925T120000Z-ci-0a1b2c3", "2026-09-25T12:00:00Z", pr=59),
        ],
        "board_ids": ["20260925T120000Z-ci-0a1b2c3"],
    },
    {
        "name": "same id replaces the entry",
        "index": {"schema": INDEX_SCHEMA, "runs": [
            entry("20260925T120000Z-ci-0a1b2c3", "2026-09-25T12:00:00Z", "incomplete"),
        ]},
        "run": RUN,
        "runs": [entry("20260925T120000Z-ci-0a1b2c3", "2026-09-25T12:00:00Z", pr=59)],
        "board_ids": ["20260925T120000Z-ci-0a1b2c3"],
    },
    {
        "name": "a run without a pull request has a null pr",
        "index": None,
        "run": run_doc("20260925T130000Z-ci-0a1b2c3", "2026-09-25T13:00:00Z"),
        "runs": [entry("20260925T130000Z-ci-0a1b2c3", "2026-09-25T13:00:00Z")],
        "board_ids": ["20260925T130000Z-ci-0a1b2c3"],
    },
    {
        "name": "a smoke run updates index.json and stays out of board.json",
        "index": None,
        "run": run_doc("20260925T140000Z-smoke-0a1b2c3", "2026-09-25T14:00:00Z", smoke=True),
        "runs": [entry("20260925T140000Z-smoke-0a1b2c3", "2026-09-25T14:00:00Z", smoke=True)],
        "board_ids": [],
    },
]


REFUSAL_CASES = [
    {"name": "incomplete run", "status": "incomplete"},
    {"name": "broken run", "status": "broken"},
]


class TestPublish(unittest.TestCase):
    def test_refuses_a_run_that_is_not_complete(self):
        for case in REFUSAL_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                pages = Path(tmp)
                run = run_doc("20260925T120000Z-ci-0a1b2c3", "2026-09-25T12:00:00Z", case["status"])
                with self.assertRaises(ValueError):
                    publish(run, pages)
                self.assertFalse((pages / "data").exists())

    def test_publish_writes_index_and_compact_board(self):
        for case in CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                pages = Path(tmp)
                if case["index"] is not None:
                    (pages / "data").mkdir()
                    (pages / "data" / "index.json").write_text(json.dumps(case["index"]))
                path = publish(case["run"], pages)
                self.assertEqual(path, pages / "data" / f"{case['run']['id']}.json")
                self.assertEqual(json.loads(path.read_text()), case["run"])
                index = json.loads((pages / "data" / "index.json").read_text())
                self.assertEqual(index, {"schema": INDEX_SCHEMA, "runs": case["runs"]})
                board = json.loads((pages / "data" / "board.json").read_text())
                self.assertEqual(board["schema"], BOARD_SCHEMA)
                self.assertEqual([r["id"] for r in board["runs"]], case["board_ids"])
                if case["board_ids"]:
                    item = board["runs"][0]
                    self.assertEqual(item, board_entry(case["run"]))
                    for dropped_key in ("cells", "loaders", "rig", "apps", "servers", "plan"):
                        self.assertNotIn(dropped_key, item)

    def test_publish_backfills_board_json_from_existing_run_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            pages = Path(tmp)
            data_dir = pages / "data"
            data_dir.mkdir()
            older = run_doc("20260924T120000Z-ci-1111111", "2026-09-24T12:00:00Z", schema="rapira-bench-run/3", sha="1111111aaaaa")
            smoke = run_doc("20260924T130000Z-smoke-2222222", "2026-09-24T13:00:00Z", smoke=True, sha="2222222bbbbb")
            (data_dir / f"{older['id']}.json").write_text(json.dumps(older))
            (data_dir / f"{smoke['id']}.json").write_text(json.dumps(smoke))
            (data_dir / "index.json").write_text(json.dumps({
                "schema": INDEX_SCHEMA,
                "runs": [
                    old_entry("20260923T120000Z-ci-73b9d30", "2026-09-23T12:00:00Z"),
                    entry(older["id"], older["started"], schema="rapira-bench-run/3", sha="1111111aaaaa"),
                    entry(smoke["id"], smoke["started"], smoke=True, sha="2222222bbbbb"),
                ],
            }))
            publish(RUN, pages)
            board = json.loads((data_dir / "board.json").read_text())
            self.assertEqual([r["id"] for r in board["runs"]], [older["id"], RUN["id"]])

    def test_rebuild_board_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            pages = Path(tmp)
            data_dir = pages / "data"
            data_dir.mkdir()
            (data_dir / f"{RUN['id']}.json").write_text(json.dumps(RUN))
            (data_dir / "index.json").write_text(json.dumps({
                "schema": INDEX_SCHEMA,
                "runs": [entry(RUN["id"], RUN["started"], pr=59)],
            }))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                status = main(["publish", "--pages-dir", str(pages), "--rebuild-board"])
            self.assertEqual(status, 0)
            self.assertEqual(out.getvalue().strip(), str(data_dir / "board.json"))
            board = json.loads((data_dir / "board.json").read_text())
            self.assertEqual(board, {"schema": BOARD_SCHEMA, "runs": [board_entry(RUN)]})
            # Rebuilding directly also returns the same path and content.
            self.assertEqual(rebuild_board(pages), data_dir / "board.json")


if __name__ == "__main__":
    unittest.main()
