"""Benchmark rig driver package."""

import json
from pathlib import Path


def write_json_atomic(
    path: Path,
    doc: dict,
    *,
    indent: int | None = 1,
    separators: tuple[str, str] | None = None,
    sort_keys: bool = False,
) -> Path:
    """Serialize doc with allow_nan=False and replace path atomically."""
    payload = json.dumps(doc, indent=indent, separators=separators, sort_keys=sort_keys, allow_nan=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_text(payload)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path
