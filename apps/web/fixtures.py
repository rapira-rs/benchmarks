"""Deterministic fixture generator for apps/web/ requests, static assets, and expected bodies."""

import html
import json
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BOUNDARY = "----RapiraBenchBoundary"
UPLOAD_BYTES = 32768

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


def echo_request() -> bytes:
    items = [{"sku": f"sku-{i:03d}", "name": f"Product item {i}", "qty": i} for i in range(1, 31)]
    return compact_json({
        "user": "bench-user",
        "tags": ["http", "json", "rapira", "mixed"],
        "items": items,
    })


def upload_payload() -> bytes:
    pattern = b"0123456789abcdef"
    return pattern * (UPLOAD_BYTES // len(pattern))


def upload_request() -> bytes:
    parts = [
        ("title", "Quarterly report"),
        ("category", "benchmarks"),
        ("notes", "Multipart streaming and spool test payload"),
    ]
    chunks = []
    for name, value in parts:
        chunks.append(
            f"--{BOUNDARY}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode()
        )
    chunks.append(
        f"--{BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="file"; filename="sample.bin"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n".encode()
        + upload_payload()
        + f"\r\n--{BOUNDARY}--\r\n".encode()
    )
    return b"".join(chunks)


def static_css() -> bytes:
    lines = ["/* Deterministic static asset for web-rapira-* benchmarks. */"]
    for i in range(1, 37):
        lines.append(
            f".bench-card-{i:02d} {{ display: flex; gap: 12px; padding: 14px 18px; "
            f"border: 1px solid #d0d7de; border-radius: 6px; background: #ffffff; }}"
        )
    return ("\n".join(lines) + "\n").encode()


def expect_item(item_id: int = 1) -> bytes:
    return compact_json({
        "id": item_id,
        "name": f"item-{item_id}",
        "category": f"cat-{item_id % 5}",
        "price_cents": 1000 + item_id * 37,
        "in_stock": True,
    })


def expect_echo() -> bytes:
    raw = echo_request()
    return compact_json({
        "user": "bench-user",
        "items": 30,
        "total_qty": sum(range(1, 31)),
        "bytes": len(raw),
    })


def expect_upload() -> bytes:
    data = upload_payload()
    crc = f"{zlib.crc32(data) & 0xFFFFFFFF:08x}"
    return compact_json({
        "fields": 3,
        "files": 1,
        "bytes": len(data),
        "crc32b": crc,
    })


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


def expect_feed() -> bytes:
    items = [
        {
            "id": i,
            "slug": f"entry-{i}",
            "title": f"Benchmark feed item number {i} for payload serialization and transfer",
            "summary": f"Deterministic summary text describing item {i} across categories and status buckets for compression testing.",
            "category": f"cat-{i % 5}",
            "score": 100 + (i * 13) % 900,
            "tags": ["php", "rapira", "http", f"bucket-{i % 7}"],
        }
        for i in range(1, 201)
    ]
    return compact_json({"count": len(items), "items": items})


def all_files() -> dict[str, bytes]:
    css = static_css()
    return {
        "echo.json": echo_request(),
        "upload.multipart": upload_request(),
        "public/assets/app.css": css,
        "expect/item.json": expect_item(1),
        "expect/echo.json": expect_echo(),
        "expect/upload.json": expect_upload(),
        "expect/fortunes.html": expect_fortunes(),
        "expect/feed.json": expect_feed(),
        "expect/app.css": css,
    }


def main() -> None:
    for rel, content in all_files().items():
        path = ROOT / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


if __name__ == "__main__":
    main()
