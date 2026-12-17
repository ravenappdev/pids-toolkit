"""A stream that speaks JSON: its messages by kind, written out whole, and its events found.

Such a stream usually names each message's kind in a key of its own ("objectType", "type"):
one kind carries the signal, a long list of numbers, and others carry events and status.
Keys are matched by their letters and digits alone, so "binSize", "bin_size" and "bin size"
are one key. Nothing here knows a vendor's format: it reads what the messages say.
"""

from __future__ import annotations

import base64
import csv
import datetime as dt
import json
import re
import zlib
from collections import Counter
from pathlib import Path
from typing import Iterator

from . import say
from .layout import seconds
from .recording import BINARY, IMAGE, KIND_NAMES, SENT, Frame, Recording

KIND = ("objecttype", "messagetype", "msgtype", "type", "kind")
TIME = ("time", "timestamp", "ts", "datetime")
CHANNEL = ("channel", "ch", "channelid", "fibre", "fiber")
POSITION = ("position", "pos", "positionm", "distance", "chainage")
WHAT = ("eventtype", "classification", "class", "label", "type")
SURE = ("confidence", "probability", "score")
LONG = 16                                  # a list longer than this is signal, not a field


def plain(key) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def find(doc: dict, names: tuple):
    """The value of the first of `names` the message has, whatever its spelling; None if none."""
    keys = {plain(k): k for k in doc}
    return next((doc[keys[n]] for n in names if n in keys), None)


def kind_of(doc) -> str:
    said = find(doc, KIND) if isinstance(doc, dict) else None
    return re.sub(r"[^a-z0-9_-]", "_", str(said).lower())[:40] if isinstance(said, (str, int)) else "message"


def parse(frame: Frame):
    """The frame as JSON (unpacked first if it came compressed), or None when it is not JSON."""
    data = frame.data
    if frame.kind == BINARY:
        try:
            data = zlib.decompress(data, wbits=47)                         # zlib or gzip, by its own header
        except zlib.error:
            pass
    try:
        return json.loads(data)
    except ValueError:
        return None


def read(recording: Recording, minutes: tuple | None = None) -> Iterator[tuple[Frame, object]]:
    """Every frame with its JSON (None when it has none). A frame holding a list of messages gives each."""
    first = next(recording.frames(limit=1), None)
    t0, t1 = (first.t + 60 * minutes[0], first.t + 60 * minutes[1]) if minutes and first else (-1e99, 1e99)
    for frame in recording.frames():
        if frame.t >= t1:
            return
        if frame.t < t0 or frame.kind == IMAGE:
            continue
        doc = parse(frame)
        if isinstance(doc, list) and doc and all(isinstance(d, dict) for d in doc):
            for d in doc:
                yield frame, d
        else:
            yield frame, doc


def leaves(doc, prefix: str = ""):
    """Every (dotted key, value) of a message; a list is one value unless it is a short list of objects."""
    for k, v in doc.items() if isinstance(doc, dict) else enumerate(doc):
        if isinstance(v, dict) or (isinstance(v, list) and len(v) <= LONG and any(isinstance(x, (dict, list)) for x in v)):
            yield from leaves(v, f"{prefix}{k}.")
        else:
            yield f"{prefix}{k}", v


def flat(doc) -> dict:
    """The message as one row: nested keys joined with dots, a long list as its length."""
    return {k: (f"[{len(v)} values]" if len(v) > LONG else json.dumps(v)) if isinstance(v, list) else v
            for k, v in leaves(doc)}


def _shape(v) -> str:
    if isinstance(v, list):
        inner = sorted({type(x).__name__ for x in v[:50]}) or ["empty"]
        return f"list of {'/'.join(inner)}" + (" (long)" if len(v) > LONG else "")
    return {"str": "text", "int": "number", "float": "number", "bool": "yes/no", "NoneType": "empty"}.get(type(v).__name__, "?")


def dump(recording: Recording, out, minutes: tuple | None = None) -> dict:
    """Write every message, whole, as JSON: one file per kind, one message a line, in arrival order.

    <kind>.jsonl   the messages of that kind, each with "_received" (arrival, unix seconds) added
    <kind>.csv     the same as a table, for kinds that are fields only (events, status), not signal
    other.jsonl    frames that are not JSON: text as text, bytes as base64
    fields.txt     every key of every kind and what it holds: structure only, no value from the data
    """
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    files, counts, shapes, tables = {}, Counter(), {}, {}

    def write(kind: str, row: dict) -> None:
        if kind not in files:
            files[kind] = open(out / f"{kind}.jsonl", "w", encoding="utf-8")
        files[kind].write(json.dumps(row, ensure_ascii=False) + "\n")
        counts[kind] += 1
        if sum(counts.values()) % 20000 == 0:
            say(f"{sum(counts.values())} messages written")

    try:
        for frame, doc in read(recording, minutes):
            if not isinstance(doc, dict):
                try:
                    body = {"text": frame.data.decode("utf-8")} if frame.kind != BINARY else None
                except UnicodeDecodeError:
                    body = None
                write("other", {"_received": round(frame.t, 6), "_frame": KIND_NAMES[frame.kind], "_bytes": len(frame.data),
                                **(body or {"base64": base64.b64encode(frame.data).decode()})})
                continue
            kind = ("sent_" if frame.kind == SENT else "") + kind_of(doc)
            write(kind, {**doc, "_received": round(frame.t, 6)})
            seen = shapes.setdefault(kind, {})
            for k, v in leaves(doc):
                seen.setdefault(k, Counter())[_shape(v)] += 1
            if not any(isinstance(v, list) and len(v) > LONG for v in doc.values()):
                tables.setdefault(kind, []).append({"_received": round(frame.t, 6), **flat(doc)})
    finally:
        for f in files.values():
            f.close()
    for kind, rows in tables.items():
        names = list(dict.fromkeys(k for r in rows for k in r))
        with open(out / f"{kind}.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=names)
            w.writeheader()
            w.writerows(rows)
    lines = ["MESSAGES BY KIND (structure only: key names and what they hold; no value from the data)", ""]
    for kind in sorted(shapes):
        lines.append(f"{kind}: {counts[kind]} messages")
        lines += [f"  {k}: {', '.join(s for s, _ in c.most_common())}" for k, c in shapes[kind].items()]
        lines.append("")
    if counts["other"]:
        lines.append(f"other: {counts['other']} frames that are not JSON")
    (out / "fields.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dict(counts)


def events(recording: Recording, scale: float = 1.0, add: float = 0.0) -> list[dict]:
    """The stream's own events: messages with a place and no signal. Each is {"t", "channel", "pos_m", "what",
    "sure", "fields"}. `scale` and `add` turn the message's time into unix seconds, as the layout's time field does;
    a time that cannot be read is the arrival time.
    """
    found = []
    for frame, doc in read(recording):
        if not isinstance(doc, dict) or frame.kind == SENT or any(isinstance(v, list) and len(v) > LONG for v in doc.values()):
            continue
        pos = find(doc, POSITION)
        if not isinstance(pos, (int, float)) or isinstance(pos, bool):
            continue
        try:
            t = seconds(find(doc, TIME)) * scale + add
        except (TypeError, ValueError):
            t = frame.t
        channel, sure = find(doc, CHANNEL), find(doc, SURE)
        found.append({"t": t, "channel": int(channel) if isinstance(channel, (int, float)) else 0, "pos_m": float(pos),
                      "what": str(find(doc, WHAT) or ""), "sure": float(sure) if isinstance(sure, (int, float)) else None,
                      "fields": {"_received": round(frame.t, 6),
                                 "_time_utc": dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(), **flat(doc)}})
    return found
