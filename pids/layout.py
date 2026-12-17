"""A layout: how one frame of a recording becomes one line of the waterfall.

It is a small JSON file the probe guesses and a person can correct by hand:

    unwrap      wrappers to peel, outermost first: "zlib" (zlib or gzip), "base64", "json:path.to.value"
    values      where the per-distance numbers sit in the peeled bytes: offset, dtype, and count
                (no count: the frame's count field says, else the values run to the frame's end);
                absent when the peeled value is already a list of numbers
    fields      what else each frame says: role (time, channel, counter, count, bin_m, start_m),
                then either offset + dtype in the peeled bytes or a path in the JSON document. A
                field reads as raw * scale + add, both optional ("add": 1 turns channels 0, 1 into
                1, 2). A time may be text ("2026-01-31T09:15:02.250Z"); text with no zone is read
                as UTC, and "add" shifts it. bin_m and start_m are the frame's own word on where
                its bins lie: metres per bin, and the distance of the first
    frame_bytes the sizes signal frames have once peeled (one per fibre length); other sizes
                are other messages
    channel     the channel a frame belongs to when it carries no channel field
    only        keep only frames whose JSON says so: {"path": "displayType", "value": "..."}, for a
                stream that sends more than one kind of signal on a channel
    stream      for a byte stream with no message boundaries: the marker and frame size

When the frames do not say where their bins lie, `match` fits it per channel from the alarms.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import re
import zlib
from dataclasses import asdict, dataclass, field
from typing import Iterable, Iterator, NamedTuple

import numpy as np

from .recording import BINARY, TEXT, Frame


class Line(NamedTuple):
    t: float            # the sender's time when the frame carries one that can be read, else the arrival time
    rx: float           # arrival time on this desktop
    channel: int
    values: np.ndarray
    bin_m: float | None = None      # metres per bin and the distance of the first, when the frame says
    start_m: float | None = None


def seconds(value) -> float:
    """A time as a frame writes it, in seconds since 1970: a number, or text. Text with no zone is read as UTC."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        when = dt.datetime.fromisoformat(text)
    except ValueError:
        from .alarms import parse_time                       # day-first dates, 12-hour times, "GMT+0530"
        return parse_time(text, dt.timezone.utc)
    return (when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)).timestamp()


def zoneless(value) -> bool:
    """Text that gives a time and names no zone."""
    if not isinstance(value, str):
        return False
    try:
        float(value)
        return False
    except ValueError:
        return not re.search(r"(Z|[+-]\d{2}:?\d{2}|UTC|GMT)\s*$", value.strip(), re.I)


def dig(doc, path: str):
    for key in path.split("."):
        doc = doc[int(key)] if isinstance(doc, list) else doc[key]
    return doc


def unwrap(data, steps: list[str]):
    """Peel a frame's wrappers. Returns the innermost value and the JSON document, if one was met."""
    doc = None
    for step in steps:
        if step in ("zlib", "gzip"):
            data = zlib.decompress(data, wbits=47)           # either, told apart by its own header
        elif step == "base64":
            data = base64.b64decode(data)
        elif step.startswith("json:"):
            doc = json.loads(data)
            data = dig(doc, step[5:])
        else:
            raise ValueError(f"unknown unwrap step {step!r}")
    return data, doc


def reframe(frames: Iterable[Frame], sync: bytes, size: int) -> Iterator[Frame]:
    """Cut a byte stream back into frames at a repeating marker."""
    buf = bytearray()
    for f in frames:
        if f.kind != BINARY:
            yield f
            continue
        buf += f.data
        while True:
            i = buf.find(sync)
            if i < 0:
                del buf[: max(0, len(buf) - len(sync) + 1)]
                break
            if len(buf) - i < size:
                del buf[:i]
                break
            yield Frame(f.t, BINARY, bytes(buf[i:i + size]))
            del buf[: i + size]


@dataclass
class Layout:
    unwrap: list = field(default_factory=list)
    values: dict | None = None
    fields: list = field(default_factory=list)
    frame_bytes: list | None = None
    channel: int = 1
    stream: dict | None = None
    only: dict | None = None

    def __post_init__(self):
        if isinstance(self.frame_bytes, int):
            self.frame_bytes = [self.frame_bytes]

    @classmethod
    def load(cls, path) -> "Layout":
        with open(path) as f:
            return cls(**json.load(f))

    def save(self, path) -> None:
        with open(path, "w") as f:
            json.dump(asdict(self), f, indent=1)

    def _field(self, role: str, payload, doc, default: float) -> float:
        for f in self.fields:
            if f["role"] == role:
                raw = dig(doc, f["path"]) if "path" in f else np.frombuffer(payload, f["dtype"], 1, f["offset"])[0]
                return seconds(raw) * f.get("scale", 1.0) + f.get("add", 0.0)
        return default

    def lines(self, frames: Iterable[Frame]) -> Iterator[Line]:
        """The signal lines among the frames; anything that does not fit the layout is skipped."""
        if self.stream:
            frames = reframe(frames, bytes.fromhex(self.stream["sync"]), self.stream["frame_bytes"])
        placed = {"bin_m", "start_m"} & {f["role"] for f in self.fields}
        for f in frames:
            if f.kind not in (BINARY, TEXT):
                continue
            try:
                payload, doc = unwrap(f.data, self.unwrap)
                if self.only and dig(doc, self.only["path"]) != self.only["value"]:
                    continue
                if self.values is None:
                    values = np.asarray(payload, np.float32)
                elif self.frame_bytes and len(payload) not in self.frame_bytes:
                    continue
                else:
                    v = self.values
                    count = v.get("count") or int(self._field("count", payload, doc, 0)) \
                        or (len(payload) - v["offset"]) // np.dtype(v["dtype"]).itemsize
                    values = np.frombuffer(payload, v["dtype"], count, v["offset"])
                try:
                    t = self._field("time", payload, doc, f.t)
                except (ValueError, TypeError):              # a time we cannot read never costs the line
                    t = f.t
                where = (self._field("bin_m", payload, doc, 0.0) or None,
                         self._field("start_m", payload, doc, 0.0)) if placed else ()
                yield Line(t, f.t, int(self._field("channel", payload, doc, self.channel)), values, *where)
            except (ValueError, KeyError, IndexError, TypeError, zlib.error, OSError):
                continue
