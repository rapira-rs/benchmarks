"""Write a run file into a gh-pages checkout and update the board manifest and compact board data."""

import json
import shutil
from pathlib import Path

INDEX_SCHEMA = "rapira-bench-index/1"
BOARD_SCHEMA = "rapira-bench-board/1"
BOARD_RUN_SCHEMAS = ("rapira-bench-run/4",)
BOARD_MEASURES = ("capacity", "p99", "rss")


def _write_json(path: Path, doc: dict, *, indent: int | None = 1, separators: tuple[str, str] | None = None) -> Path:
    payload = json.dumps(doc, indent=indent, separators=separators, allow_nan=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_text(payload)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def _load_schema_doc(path: Path, expected_schema: str, list_key: str) -> dict:
    doc = json.loads(path.read_text())
    if not isinstance(doc, dict) or doc.get("schema") != expected_schema:
        schema = doc.get("schema") if isinstance(doc, dict) else type(doc).__name__
        raise ValueError(f"{path}: unsupported schema {schema!r}, expected {expected_schema!r}")
    if not isinstance(doc.get(list_key), list):
        raise TypeError(f"{path}: {list_key!r} must be a list")
    return doc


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
    """Compact summary record of one run with the fields board/app.js reads plus id for publish deduplication."""
    rounds = run["suite"].get("rounds")
    if isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 1:
        raise ValueError(f"run {run['id']} suite.rounds must be an integer >= 1, got {rounds!r}")
    summary = {}
    for target, measures in run.get("summary", {}).items():
        filtered = {key: measures[key] for key in BOARD_MEASURES if key in measures}
        if filtered:
            summary[target] = filtered
    return {
        "schema": run["schema"],
        "id": run["id"],
        "started": run["started"],
        "smoke": run["smoke"],
        "suite": {"rounds": rounds},
        "rapira": {
            "sha": run["rapira"]["sha"],
            "pr": run["rapira"].get("pr"),
        },
        "base": {
            "sha": run["base"]["sha"],
        },
        "summary": summary,
    }


def _is_board_visible(entry: dict) -> bool:
    return not entry.get("smoke") and entry.get("schema") in BOARD_RUN_SCHEMAS


def _write_board(path: Path, runs: list[dict]) -> Path:
    runs.sort(key=lambda r: r["started"])
    return _write_json(path, {"schema": BOARD_SCHEMA, "runs": runs}, indent=None, separators=(",", ":"))


def stage_board(board_dir: Path, pages_dir: Path) -> None:
    """Copy static board assets into pages_dir, replacing fonts and writing .nojekyll."""
    pages_dir.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(pages_dir / "fonts", ignore_errors=True)
    for item in board_dir.iterdir():
        if item.name == "VENDOR.md":
            continue
        dest = pages_dir / item.name
        if item.is_dir():
            shutil.copytree(item, dest, dirs_exist_ok=True)
        else:
            shutil.copy2(item, dest)
    (pages_dir / ".nojekyll").touch()


def rebuild_board(pages_dir: Path) -> Path:
    """Rebuild `data/board.json` from `data/index.json` and the visible run files in `pages_dir`."""
    data_dir = pages_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    index_path = data_dir / "index.json"
    entries = _load_schema_doc(index_path, INDEX_SCHEMA, "runs")["runs"] if index_path.exists() else []
    board_runs = []
    for entry in entries:
        if not _is_board_visible(entry):
            continue
        run_path = data_dir / f"{entry['id']}.json"
        if not run_path.is_file():
            raise FileNotFoundError(f"missing run file for index entry {entry['id']}: {run_path}")
        board_runs.append(board_entry(json.loads(run_path.read_text())))
    return _write_board(data_dir / "board.json", board_runs)


def publish(run: dict, pages_dir: Path) -> Path:
    """Write `data/<id>.json`, update `data/index.json` and `data/board.json`, and return the run path."""
    if run["status"] != "complete":
        raise ValueError(f"run {run['id']} is {run['status']}; publish only a complete run")
    data_dir = pages_dir / "data"
    data = data_dir / f"{run['id']}.json"
    index_path = data_dir / "index.json"
    if index_path.exists():
        index = _load_schema_doc(index_path, INDEX_SCHEMA, "runs")
    else:
        index = {"schema": INDEX_SCHEMA, "runs": []}
    board_path = data_dir / "board.json"
    if board_path.exists():
        board_doc = _load_schema_doc(board_path, BOARD_SCHEMA, "runs")
    else:
        board_doc = None
    # Validate board entry before writing any files.
    new_board_entry = board_entry(run) if _is_board_visible(run) else None
    _write_json(data, run, indent=1)
    runs = [r for r in index["runs"] if r["id"] != run["id"]]
    runs.append(index_entry(run))
    runs.sort(key=lambda r: r["started"])
    index["runs"] = runs
    _write_json(index_path, index, indent=1)
    if board_doc is not None:
        board_runs = [r for r in board_doc["runs"] if r["id"] != run["id"]]
        if new_board_entry is not None:
            board_runs.append(new_board_entry)
        _write_board(board_path, board_runs)
    else:
        rebuild_board(pages_dir)
    return data
