"""Deterministic fixture generator for apps/db/ expected probe responses."""

import html
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent

FORTUNES = {
    1: "fortune: No such file or directory",
    2: "A computer scientist is someone who fixes things that aren't broken.",
    3: "After enough decimal places, nobody gives a damn.",
    4: "A bad random number generator: 1, 1, 1, 1, 1, 4.33e+67, 1, 1, 1",
    5: "A computer program does what you tell it to do, not what you want it to do.",
    6: "Emacs is a nice operating system, but I prefer UNIX. \u2014 Tom Christaensen",
    7: "Any program that runs right is obsolete.",
    8: "A list is only as strong as its weakest link. \u2014 Donald Knuth",
    9: "Feature: A bug with seniority.",
    10: "Computers make very fast, very accurate mistakes.",
    11: '<script>alert("This should not be displayed in a browser alert box.");</script>',
    12: "\u30d5\u30ec\u30fc\u30e0\u30ef\u30fc\u30af\u306e\u30d9\u30f3\u30c1\u30de\u30fc\u30af",
}


def compact_json(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()


def world_number(row_id: int) -> int:
    return ((row_id * 1103515245 + 12345) % 10000) + 1


def query_ids(count: int, seed: int) -> list[int]:
    return [((seed * 197 + i * 997) % 10000) + 1 for i in range(count)]


def expect_db(row_id: int = 1) -> bytes:
    return compact_json({"id": row_id, "randomNumber": world_number(row_id)})


def expect_queries(count: int = 5, seed: int = 1) -> bytes:
    rows = [{"id": row_id, "randomNumber": world_number(row_id)} for row_id in query_ids(count, seed)]
    return compact_json(rows)


def expect_fortunes() -> bytes:
    rows = dict(FORTUNES)
    rows[0] = "Additional fortune added at request time."
    # PHP asort compares UTF-8 strings by raw byte order.
    ordered = sorted(rows.items(), key=lambda pair: pair[1].encode())
    body = "<!DOCTYPE html><html><head><title>Fortunes</title></head><body><table><tr><th>id</th><th>message</th></tr>"
    for row_id, message in ordered:
        escaped = html.escape(message, quote=True).replace("&#x27;", "&#039;")
        body += f"<tr><td>{row_id}</td><td>{escaped}</td></tr>"
    return (body + "</table></body></html>\n").encode()


def all_files() -> dict[str, bytes]:
    return {
        "expect/db.json": expect_db(1),
        "expect/queries.json": expect_queries(5, 1),
        "expect/fortunes.html": expect_fortunes(),
    }


def main() -> None:
    for rel, content in all_files().items():
        path = ROOT / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


if __name__ == "__main__":
    main()
