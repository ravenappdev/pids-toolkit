"""A recording: everything a source sent, byte for byte, each piece with its arrival time.

Nothing here understands the data. A recording is a folder of append-only segment files,
so a crash loses at most the piece being written and a restart carries on in a new segment.
"""

from __future__ import annotations

import json
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

BINARY, TEXT, SENT, IMAGE = range(4)   # received bytes, received text, text we sent, a screen picture
KIND_NAMES = ("binary", "text", "sent", "image")
_HEAD = struct.Struct("<dBI")          # arrival time, kind, length
_META = "recording.json"


@dataclass
class Frame:
    t: float
    kind: int
    data: bytes


class Recording:
    def __init__(self, path):
        self.path = Path(path)
        if not (self.path / _META).exists():
            raise FileNotFoundError(f"{self.path} is not a recording (no {_META})")
        self.meta = json.loads((self.path / _META).read_text())

    def segments(self) -> list[Path]:
        return sorted(self.path.glob("seg-*.rec"))

    def frames(self, *kinds: int, limit: int | None = None) -> Iterator[Frame]:
        """Frames in arrival order; a half-written last frame is ignored."""
        n = 0
        for seg in self.segments():
            with open(seg, "rb") as f:
                while True:
                    head = f.read(_HEAD.size)
                    if len(head) < _HEAD.size:
                        break
                    t, kind, size = _HEAD.unpack(head)
                    if kinds and kind not in kinds:
                        f.seek(size, 1)
                        continue
                    data = f.read(size)
                    if len(data) < size:
                        break
                    yield Frame(t, kind, data)
                    n += 1
                    if limit and n >= limit:
                        return


class Writer:
    """Appends frames; starts a new segment at `segment_mb`, drops the oldest past `keep_gb`."""

    def __init__(self, path, source: str, segment_mb: float = 256, keep_gb: float | None = None, **meta):
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)
        if not (self.path / _META).exists():
            from . import __version__
            (self.path / _META).write_text(json.dumps(
                {"source": source, "started": time.time(), "toolkit": __version__, **meta}, indent=1))
        self.segment_bytes = int(segment_mb * 1e6)
        self.keep_bytes = int(keep_gb * 1e9) if keep_gb else None
        self.frames = self.bytes = 0
        self._file = None
        self._next = 1 + max((int(p.stem[4:]) for p in self.path.glob("seg-*.rec")), default=0)

    def write(self, kind: int, data: bytes, t: float | None = None) -> None:
        if self._file is None or self._file.tell() >= self.segment_bytes:
            self._roll()
        self._file.write(_HEAD.pack(time.time() if t is None else t, kind, len(data)))
        self._file.write(data)
        self.frames += 1
        self.bytes += len(data)

    def _roll(self) -> None:
        self.close()
        self._file = open(self.path / f"seg-{self._next:06d}.rec", "wb")
        self._next += 1
        if self.keep_bytes:
            old = sorted(self.path.glob("seg-*.rec"))[:-1]
            while old and sum(p.stat().st_size for p in old) > self.keep_bytes:
                old.pop(0).unlink()

    def close(self) -> None:
        if self._file:
            self._file.close()
            self._file = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
