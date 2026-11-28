"""Write a run file into a gh-pages checkout and update the board manifest and compact board data."""

import json
from pathlib import Path

INDEX_SCHEMA = "rapira-bench-index/1"
BOARD_SCHEMA = "rapira-bench-board/1"
BOARD_RUN_SCHEMAS = ("rapira-bench-run/3", "rapira-bench-run/4")


def index_entry(run: dict) -> dict:
    return {
        "id": run["id"],
        "schema": run["schema"],
        "started": run["started"],
        "suite": run["suite"]["name"],
        "rapira_sha": run["rapira"]["sha"],
        "base_sha": run["base"]["sha"],
        "rapira_version": run["rapira"]["version"],
        "status": run["status"],
        "smoke": run["smoke"],
        "pr": run["rapira"]["pr"]["number"] if run["rapira"]["pr"] else None,
    }


def board_entry(run: dict) -> dict:
    """Compact summary record of one run containing only the fields board/app.js reads."""
    return {
        "schema": run["schema"],
        "id": run["id"],
        "started": run["started"],
        "smoke": run["smoke"],
        "suite": {"name": run["suite"]["name"], "rounds": run["suite"].get("rounds")},
        "rapira": {
            "sha": run["rapira"]["sha"],
            "version": run["rapira"]["version"],
            "pr": run["rapira"].get("pr"),
        },
        "base": {
            "sha": run["base"]["sha"],
            "version": run["base"]["version"],
        },
        "summary": run.get("summary", {}),
    }


def _is_board_visible(entry: dict) -> bool:
    return not entry.get("smoke") and entry.get("schema") in BOARD_RUN_SCHEMAS


def _write_board(path: Path, runs: list[dict]) -> Path:
    runs.sort(key=lambda r: r["started"])
    path.write_text(json.dumps({"schema": BOARD_SCHEMA, "runs": runs}, separators=(",", ":")) + "\n")
    return path


def rebuild_board(pages_dir: Path) -> Path:
    """Rebuild `data/board.json` from `data/index.json` and the visible run files in `pages_dir`."""
    data_dir = pages_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    index_path = data_dir / "index.json"
    entries = json.loads(index_path.read_text())["runs"] if index_path.exists() else []
    board_runs = []
    for entry in entries:
        if not _is_board_visible(entry):
            continue
        run_path = data_dir / f"{entry['id']}.json"
        if run_path.is_file():
            board_runs.append(board_entry(json.loads(run_path.read_text())))
    return _write_board(data_dir / "board.json", board_runs)


def publish(run: dict, pages_dir: Path) -> Path:
    """Write `data/<id>.json`, update `data/index.json` and `data/board.json`, and return the run path."""
    if run["status"] != "complete":
        raise ValueError(f"run {run['id']} is {run['status']}; publish only a complete run")
    data = pages_dir / "data" / f"{run['id']}.json"
    data.parent.mkdir(parents=True, exist_ok=True)
    data.write_text(json.dumps(run, indent=1) + "\n")
    index_path = data.parent / "index.json"
    if index_path.exists():
        index = json.loads(index_path.read_text())
    else:
        index = {"schema": INDEX_SCHEMA, "runs": []}
    runs = [r for r in index["runs"] if r["id"] != run["id"]]
    runs.append(index_entry(run))
    runs.sort(key=lambda r: r["started"])
    index["runs"] = runs
    index_path.write_text(json.dumps(index, indent=1) + "\n")
    board_path = data.parent / "board.json"
    if board_path.exists():
        board_runs = [r for r in json.loads(board_path.read_text())["runs"] if r["id"] != run["id"]]
        if _is_board_visible(run):
            board_runs.append(board_entry(run))
        _write_board(board_path, board_runs)
    else:
        rebuild_board(pages_dir)
    return data
