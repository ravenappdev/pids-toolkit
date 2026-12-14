"""A layout: how one frame of a recording becomes one line of the waterfall.

It is a small JSON file the probe guesses and a person can correct by hand:

    unwrap      wrappers to peel, outermost first: "zlib" (zlib or gzip), "base64", "json:path.to.value"
    values      where the per-distance numbers sit in the peeled bytes: offset, dtype, and count
                (no count: the frame's count field says, else the values run to the frame's end);
                absent when the peeled value is already a list of numbers
    fields      what else each frame says: role (time, channel, counter, count), then either
                offset + dtype in the peeled bytes or a path in the JSON document. A field reads
                as raw * scale + add, both optional ("add": 1 turns channels 0, 1 into 1, 2)
    frame_bytes the sizes signal frames have once peeled (one per fibre length); other sizes
                are other messages
    channel     the channel a frame belongs to when it carries no channel field
    stream      for a byte stream with no message boundaries: the marker and frame size

Where the bins lie along the fibre is not part of the format: `match` fits it per channel.
"""

from __future__ import annotations

import base64
import json
import zlib
from dataclasses import asdict, dataclass, field
from typing import Iterable, Iterator, NamedTuple

import numpy as np

from .recording import BINARY, TEXT, Frame


class Line(NamedTuple):
    t: float            # the sender's time when the frame carries one, else the arrival time
    rx: float           # arrival time on this desktop
    channel: int
    values: np.ndarray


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
                return float(raw) * f.get("scale", 1.0) + f.get("add", 0.0)
        return default

    def lines(self, frames: Iterable[Frame]) -> Iterator[Line]:
        """The signal lines among the frames; anything that does not fit the layout is skipped."""
        if self.stream:
            frames = reframe(frames, bytes.fromhex(self.stream["sync"]), self.stream["frame_bytes"])
        for f in frames:
            if f.kind not in (BINARY, TEXT):
                continue
            try:
                payload, doc = unwrap(f.data, self.unwrap)
                if self.values is None:
                    values = np.asarray(payload, np.float32)
                elif self.frame_bytes and len(payload) not in self.frame_bytes:
                    continue
                else:
                    v = self.values
                    count = v.get("count") or int(self._field("count", payload, doc, 0)) \
                        or (len(payload) - v["offset"]) // np.dtype(v["dtype"]).itemsize
                    values = np.frombuffer(payload, v["dtype"], count, v["offset"])
                yield Line(self._field("time", payload, doc, f.t), f.t,
                           int(self._field("channel", payload, doc, self.channel)), values)
            except (ValueError, KeyError, IndexError, TypeError, zlib.error, OSError):
                continue
