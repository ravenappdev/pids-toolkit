"""Read a browser DevTools export (HAR) of the waterfall page.

It answers the first question on site with nothing installed but the browser: where does
the page get its data? Every address is listed by how much it carried, and each WebSocket's
frames become a recording, with the messages the page sent to subscribe kept for `record`.
Header and query NAMES are kept; their values (cookies, tokens) are not.
"""

from __future__ import annotations

import base64
import csv
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .recording import BINARY, SENT, TEXT, Writer


def import_har(path, out) -> tuple[list[dict], list[Path]]:
    """Returns the request table (largest first) and the recordings made from WebSocket traffic."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    with open(path, encoding="utf-8-sig") as f:
        entries = json.load(f)["log"]["entries"]
    rows, streams = [], []
    for e in entries:
        u = urlsplit(e["request"]["url"])
        messages = e.get("_webSocketMessages")
        reply = e.get("response", {})
        size = sum(len(m.get("data", "")) for m in messages) if messages else max(
            reply.get("bodySize") or 0, reply.get("content", {}).get("size") or 0)
        address = f"{u.scheme}://{u.netloc}{u.path}"
        rows.append({
            "bytes": size, "messages": len(messages or []),
            "kind": "websocket" if messages is not None or u.scheme in ("ws", "wss") else e.get("_resourceType", ""),
            "method": e["request"].get("method", ""), "address": address,
            "query_names": " ".join(sorted(parse_qs(u.query))), "status": reply.get("status", ""),
            "type": reply.get("content", {}).get("mimeType", ""),
            "request_header_names": " ".join(sorted({h["name"] for h in e["request"].get("headers", [])}))})
        if messages:
            folder = out / f"stream-{len(streams) + 1}"
            sent = []
            with Writer(folder, address) as w:
                for m in messages:
                    binary = m.get("opcode") == 2
                    data = base64.b64decode(m["data"]) if binary else m["data"].encode()
                    if m.get("type") == "send":
                        w.write(SENT, data, m["time"])
                        if not binary:
                            sent.append(m["data"])
                    else:
                        w.write(BINARY if binary else TEXT, data, m["time"])
            (folder / "sent.json").write_text(json.dumps(sent, indent=1))
            streams.append(folder)
    rows.sort(key=lambda r: -r["bytes"])
    with open(out / "requests.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["bytes"])
        w.writeheader()
        w.writerows(rows)
    return rows, streams
