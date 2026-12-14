"""Work out an unknown frame format from a recording.

The probe knows nothing of any vendor. It leans on three things true of any waterfall feed:
frames of one kind share a size, the per-distance numbers fill most of each frame, and a
header's bytes behave differently from signal (constant, counting up, or telling the time).
Its guess is a Layout to check against the picture it draws, and to correct by hand.
"""

from __future__ import annotations

import base64
import json
import re
import zlib
from collections import Counter

import numpy as np

from .layout import Layout, dig, reframe
from .recording import BINARY, TEXT, Recording

DAY = 86400.0
_B64 = re.compile(r"^[A-Za-z0-9+/=\s]{64,}$")
_INTS = {1: ("|u1", "|i1"), 2: ("<u2", ">u2", "<i2", ">i2"), 4: ("<u4", ">u4", "<i4", ">i4"), 8: ("<u8", ">u8")}
_FLOATS = {4: ("<f4", ">f4"), 8: ("<f8", ">f8")}


def probe(recording: Recording, limit: int = 600) -> tuple[Layout, list[str]]:
    """A layout for the recording's signal frames, and a description that carries no values."""
    frames = list(recording.frames(BINARY, TEXT, limit=limit))
    if not frames:
        raise ValueError("the recording holds no data frames")
    notes, stream = [], None
    if recording.meta.get("source", "").startswith("tcp"):
        found = _find_sync(b"".join(f.data for f in frames if f.kind == BINARY))
        if found:
            stream = {"sync": found[0].hex(), "frame_bytes": found[1]}
            frames = list(reframe(frames, *found))
            notes.append(f"byte stream: frames of {found[1]} bytes, found by a marker that repeats")
    by_kind = {k: [f for f in frames if f.kind == k] for k in (BINARY, TEXT)}
    main = max(by_kind.values(), key=lambda fs: sum(len(f.data) for f in fs))
    rest = [f for f in frames if f.kind != main[0].kind]

    steps, items, docs, index = _peel([f.data for f in main])
    main = [main[i] for i in index]
    layout = Layout(unwrap=steps, stream=stream)
    if isinstance(items[0], (bytes, bytearray)):
        size = Counter(len(i) for i in items).most_common(1)[0][0]
        keep = [i for i, item in enumerate(items) if len(item) == size]
        if len(keep) < 8:
            raise ValueError("too few same-sized frames to compare; record for longer")
        if len(keep) < len(items):
            notes.append(f"{len(items) - len(keep)} frames of other sizes are other messages")
        main, docs = [main[i] for i in keep], [docs[i] for i in keep] if docs else None
        data = np.frombuffer(b"".join(items[i] for i in keep), np.uint8).reshape(len(keep), size)
        layout.frame_bytes = size
        layout.values, layout.fields = _binary(data, np.array([f.t for f in main]))
    rx = np.array([f.t for f in main])
    if docs:
        layout.fields += _json_fields(docs, rx, steps[[s.startswith("json:") for s in steps].index(True)][5:])

    channels = _channels(layout, main, rx)
    rate = len(rx) / max(rx[-1] - rx[0], 1e-9) / channels
    per_s = sum(len(f.data) for f in frames) / max(frames[-1].t - frames[0].t, 1e-9)
    return layout, _describe(layout, main, rest, notes, channels, rate, per_s)


# --- wrappers ---------------------------------------------------------------------------

def _peel(items: list) -> tuple[list[str], list, list | None, list[int]]:
    """Find compression, JSON and base64 wrappers around the signal, outermost first.

    Returns the steps, the peeled signal of each frame that has one, their JSON documents
    (if JSON was met) and which of the frames those are.
    """
    steps, docs, index = [], None, list(range(len(items)))
    for _ in range(4):
        try:
            items = [zlib.decompress(i, wbits=47) for i in items]          # zlib or gzip, by its own header
            steps.append("zlib")
            continue
        except (zlib.error, TypeError):
            pass
        parsed = []
        for n, item in zip(index, items):
            try:
                parsed.append((n, json.loads(item)))
            except (ValueError, TypeError):
                pass
        if len(parsed) < len(items) // 2:
            break                                                          # not JSON: plain bytes
        path, kind = _signal_path(max(parsed, key=lambda p: len(p[1]) if isinstance(p[1], (dict, list)) else 0)[1])
        parsed = [(n, d) for n, d in parsed if _has(d, path)]
        index, docs = [n for n, _ in parsed], [d for _, d in parsed]
        items = [dig(d, path) for d in docs]
        steps.append("json:" + path)
        if kind == "list":
            break
        items = [base64.b64decode(i) for i in items]
        steps.append("base64")
    return steps, items, docs, index


def _leaves(doc, prefix=""):
    if isinstance(doc, dict):
        for k, v in doc.items():
            yield from _leaves(v, f"{prefix}{k}.")
    else:
        yield prefix[:-1], doc


def _has(doc, path):
    try:
        dig(doc, path)
        return True
    except (KeyError, IndexError, TypeError):
        return False


def _signal_path(doc) -> tuple[str, str]:
    """The longest list of numbers, or failing that the longest base64 string."""
    best = ("", "", 0)
    for path, v in _leaves(doc):
        if isinstance(v, list) and len(v) >= 16 and all(isinstance(x, (int, float)) for x in v[:64]):
            size, kind = len(v) * 8, "list"
        elif isinstance(v, str) and _B64.match(v):
            size, kind = len(v), "base64"
        else:
            continue
        if size > best[2]:
            best = (path, kind, size)
    if not best[0]:
        raise ValueError("JSON frames with no list of numbers and no base64 block")
    return best[0], best[1]


def _find_sync(buf: bytes, sample: int = 4_000_000) -> tuple[bytes, int] | None:
    """In a byte stream, a 4-byte marker that recurs at one fixed spacing: the frame size."""
    a = np.frombuffer(buf[:sample], np.uint8).astype(np.uint32)
    if len(a) < 64:
        return None
    grams = a[:-3] | a[1:-2] << 8 | a[2:-1] << 16 | a[3:] << 24
    values, counts = np.unique(grams, return_counts=True)
    best = None
    for v in values[np.argsort(-counts)[:64]]:
        at = np.flatnonzero(grams == v)
        gaps = np.diff(at)
        if len(at) >= 4 and gaps.min() == gaps.max() and gaps[0] >= 16:
            if best is None or at[0] < best[2]:
                best = (int(v).to_bytes(4, "little"), int(gaps[0]), at[0])
    return best[:2] if best else None


# --- binary frames ----------------------------------------------------------------------

def _view(data: np.ndarray, start: int, dtype: str, count: int | None = None) -> np.ndarray:
    size = np.dtype(dtype).itemsize
    count = (data.shape[1] - start) // size if count is None else count
    return np.ascontiguousarray(data[:, start:start + count * size]).view(dtype)


def _distinct(data: np.ndarray) -> np.ndarray:
    """How many different values each column takes across the frames."""
    return (np.diff(np.sort(data, axis=0), axis=0) != 0).sum(axis=0) + 1


def _binary(data: np.ndarray, rx: np.ndarray) -> tuple[dict, list]:
    n, size = data.shape
    spread = np.log2(_distinct(data)) / np.log2(min(n, 256))

    # The width of one value: the signal half of the frame repeats its byte pattern at that period.
    tail = spread[size // 2:][::-1]
    lanes = np.array([np.median(tail[j::8]) for j in range(8)])
    width = next(k for k in (1, 2, 4, 8) if np.abs(lanes - np.tile(lanes[:k], 8 // k)).max() < 0.08)

    # Its type and alignment: the right reading changes least from one frame to the next,
    # because only then do a value's high and low bytes move together.
    mid, readings = size // 4, []
    for phase in range(width):
        start = mid - (mid - phase) % width
        for rank, dtype in enumerate(_FLOATS.get(width, ()) + _INTS[width]):
            with np.errstate(invalid="ignore", over="ignore"):
                v = _view(data, start, dtype, size // 2 // width).astype(np.float64)
                if dtype[1] != "f" or _sane_floats(v):
                    change = np.median(np.mean(np.diff(v, axis=0) ** 2, axis=0))     # the typical bin, not the events
                    readings.append((dtype[1] != "f", float(change), rank, phase, dtype))
    *_, phase, dtype = min(readings)        # sane floats are floats; on a tie, unsigned before signed

    # Where the signal starts: the first long run of values that neither stand still nor count.
    v = _view(data, phase, dtype).astype(np.float64)
    step = np.diff(v, axis=0)
    live = (step != 0).any(axis=0) & ~((step >= 0).all(axis=0) | (step <= 0).all(axis=0))
    runs = np.convolve(live, np.ones(16, int), "valid") == 16
    if not runs.any():
        raise ValueError("no run of signal values found; the frames may be encrypted or all alike")
    offset = phase + int(np.argmax(runs)) * width
    count = (size - offset) // width

    # A header number that says how many values follow settles the start exactly.
    fields = []
    for at, kind in ((at, kind) for at in range(offset) for kind in ("<u4", ">u4", "<u2", ">u2")):
        if at + np.dtype(kind).itemsize > offset:
            continue
        said = _view(data, at, kind, 1)[:, 0]
        start = size - int(said[0]) * width
        if said.min() == said.max() and at + np.dtype(kind).itemsize <= start <= offset \
                and (offset - start) % width == 0 and offset - start <= 64 * width:
            offset, count = start, int(said[0])
            fields.append({"role": "count", "offset": at, "dtype": kind})
            break
    fields += _header_fields(data[:, :offset], rx, fields)
    return {"offset": offset, "dtype": dtype, "count": count}, sorted(fields, key=lambda f: f["offset"])


def _sane_floats(v: np.ndarray) -> bool:
    if not np.isfinite(v).all():
        return False
    mag = np.abs(v[v != 0])
    return mag.size > v.size // 10 and 1e-9 < np.median(mag) < 1e15 and mag.min() > 1e-30


def _header_fields(head: np.ndarray, rx: np.ndarray, taken: list) -> list:
    """Name the header's moving parts: the time, counters, and the channel number."""
    n, size = head.shape
    used = np.zeros(size, bool)
    for f in taken:
        used[f["offset"]:f["offset"] + np.dtype(f["dtype"]).itemsize] = True
    moving = _distinct(head) > 1
    found = []

    def scan(widths, test, anchored=True):
        """Try each free place. A count or channel number must change in its lowest byte;
        a time may tick in steps too coarse to reach it."""
        for w in widths:
            for start in range(size - w + 1):
                for order in ("<", ">") if w > 1 else ("|",):
                    low = start + w - 1 if order == ">" else start
                    if used[start:start + w].any() or not (moving[low] if anchored else moving[start:start + w].any()):
                        continue
                    for dtype in ([order + "f8"] if w == 8 else []) + [f"{order}u{w}"]:
                        with np.errstate(invalid="ignore", over="ignore"):
                            role = test(_view(head, start, dtype, 1)[:, 0].astype(np.float64), w)
                        if role:
                            used[start:start + w] = True
                            found.append({"offset": start, "dtype": dtype, **role})
                            break

    def is_time(v, w):
        if np.isfinite(v).all() and (np.diff(v) >= 0).mean() > 0.95:
            for scale in (1.0, 1e-3, 1e-6, 1e-9) if w == 8 else (1.0,):
                if np.abs(v * scale - rx).max() < 2 * DAY:
                    return {"role": "time", "scale": scale}

    def is_counter(v, w):
        step = np.diff(v)                                     # a wrap is a big step down
        if ((step == 0) | (step == 1) | (step < -100)).all() and (step == 1).mean() >= 0.3:
            return {"role": "counter"}

    def is_channel(v, w):
        values, counts = np.unique(v, return_counts=True)
        step = np.diff(v)
        if 2 <= len(values) <= 64 and (step > 0).any() and (step < 0).any() and counts.min() >= 0.02 * n:
            return {"role": "channel", "distinct": len(values)}

    scan((8, 4), is_time, anchored=False)
    scan((4, 2, 1), is_counter)
    scan((1,), is_channel)
    channels = sorted((f for f in found if f["role"] == "channel"), key=lambda f: f.pop("distinct"))
    return [f for f in found if f["role"] != "channel"] + channels[:1]


def _json_fields(docs: list, rx: np.ndarray, signal: str) -> list:
    fields, seen = [], set()
    for path, first in _leaves(docs[0]):
        if path == signal or isinstance(first, (bool, str, list)) or first is None:
            continue
        try:
            v = np.array([float(dig(d, path)) for d in docs])
        except (KeyError, TypeError, ValueError):
            continue
        step = np.diff(v)
        role = None
        for scale in (1.0, 1e-3, 1e-6, 1e-9):
            if (step >= 0).mean() > 0.95 and np.abs(v * scale - rx).max() < 2 * DAY:
                role = {"role": "time", "scale": scale}
        if role is None and (step >= 0).all() and (step <= 1).all() and step.max() == 1:
            role = {"role": "counter"}
        if role is None and 2 <= len(np.unique(v)) <= 64 and not (step >= 0).all() and (v == v.astype(int)).all():
            role = {"role": "channel"}
        if role and role["role"] not in seen:
            seen.add(role["role"])
            fields.append({"path": path, **role})
    return fields


# --- the description --------------------------------------------------------------------

def _channels(layout: Layout, frames: list, rx: np.ndarray) -> int:
    return max(1, len({line.channel for line in layout.lines(frames[:200])}))


def _describe(layout: Layout, main: list, rest: list, notes: list, channels: int, rate: float, per_s: float) -> list:
    """What the format is, with no value from the data in it: safe to ask permission to take away."""
    kind = "text (JSON)" if main[0].kind == TEXT else "binary"
    out = ["FORMAT DESCRIPTION (structure only: sizes, types and field names; no value from the data)", "",
           f"Signal frames: {kind}, {channels} channel(s), {rate:.2f} lines per second per channel",
           f"Volume: {per_s / 1e3:.0f} kB per second, {per_s * DAY / 1e9:.1f} GB per day"]
    if layout.unwrap:
        out.append("Wrapped as: " + ", then ".join(s.split(":")[0] if s.startswith("json") else s for s in layout.unwrap))
    for path in sorted({f["path"] for f in layout.fields if "path" in f} |
                       {s[5:] for s in layout.unwrap if s.startswith("json:")}):
        role = next((f["role"] for f in layout.fields if f.get("path") == path), "signal")
        out.append(f"  JSON key {path!r}: {role}")
    if layout.values:
        v, size = layout.values, layout.frame_bytes
        width = np.dtype(v["dtype"]).itemsize
        out += ["", f"Frame of {size} bytes once unwrapped:", "  offset  bytes  what"]
        at = 0
        for f in [f for f in layout.fields if "offset" in f]:
            w = np.dtype(f["dtype"]).itemsize
            if f["offset"] > at:
                out.append(f"  {at:6d}  {f['offset'] - at:5d}  constant or unknown")
            unit = {1.0: " in seconds", 1e-3: " in milliseconds", 1e-6: " in microseconds",
                    1e-9: " in nanoseconds"}.get(f.get("scale"), "")
            out.append(f"  {f['offset']:6d}  {w:5d}  {f['role']}, {_kind(f['dtype'])}{unit}")
            at = f["offset"] + w
        if v["offset"] > at:
            out.append(f"  {at:6d}  {v['offset'] - at:5d}  constant or unknown")
        out.append(f"  {v['offset']:6d}  {v['count'] * width:5d}  signal: {v['count']} values, {_kind(v['dtype'])}")
        left = size - v["offset"] - v["count"] * width
        if left:
            out.append(f"  {size - left:6d}  {left:5d}  trailer")
    if rest:
        keys = set()
        for f in rest[:200]:
            try:
                keys |= set(json.loads(f.data))
            except (ValueError, TypeError):
                pass
        what = f"JSON with keys {sorted(keys)}" if keys else "not JSON"
        out += ["", f"Other messages on the same connection: {len(rest)} in the sample, {what}"]
    return out + ([""] + ["Note: " + n for n in notes] if notes else [])


def _kind(dtype: str) -> str:
    d = np.dtype(dtype)
    name = {"u": "unsigned integer", "i": "signed integer", "f": "float"}[d.kind]
    order = "" if d.itemsize == 1 else (", big-endian" if dtype[0] == ">" else ", little-endian")
    return f"{d.itemsize * 8}-bit {name}{order}"
