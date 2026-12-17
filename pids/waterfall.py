"""The decoded signal on disk: time down, distance across, in ten-minute chunks.

Each chunk keeps its own noise floor and spread per distance bin, so a window is read as
"how many times the usual noise" (sigma). That one unit holds along a fibre whose far end
is noisier, and across number formats.

Each channel has its own scale: the chainage of bin 0 and the metres per bin, negative for
a fibre laid against the chainage (the two fibres of a station usually run opposite ways).
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import numpy as np

from .layout import Layout, Line
from .recording import Recording

CHUNK_SECONDS = 600.0
_META = "waterfall.json"


def noise_floor(values: np.ndarray, sample: int = 400) -> tuple[np.ndarray, np.ndarray]:
    """Per bin, the usual level and the usual spread, both robust to events up to half the time.

    Taken from `sample` lines spread evenly through the window: as good as all of them, far sooner.
    """
    values = values[::max(1, len(values) // sample)]
    floor = np.median(values, axis=0).astype(np.float32)
    spread = (1.4826 * np.median(np.abs(values - floor), axis=0)).astype(np.float32)
    quiet = float(np.median(spread[spread > 0])) if (spread > 0).any() else 1.0
    return floor, np.maximum(spread, 0.1 * quiet)


class Waterfall:
    def __init__(self, path):
        self.path = Path(path)
        if not (self.path / _META).exists():
            raise FileNotFoundError(f"{self.path} is not a decoded waterfall (no {_META})")
        self.meta = json.loads((self.path / _META).read_text())
        self.channels = sorted(int(c) for c in self.meta["channels"])
        self._loaded: dict[str, dict] = {}                 # the last few chunks read, kept in memory

    def scale(self, channel: int) -> tuple[float | None, float]:
        """Metres per bin (None until known) and the chainage of bin 0, in metres."""
        info = self.info(channel)
        return info.get("bin_m"), info.get("start_m", 0.0)

    def said(self, channel: int) -> tuple[float, float] | None:
        """Metres per bin and the first bin's distance as the frames themselves gave them, if they did."""
        said = self.info(channel).get("said")
        return tuple(said) if said else None

    def forget(self) -> None:
        """Drop every channel's scale, so that `match` fits it from the alarms instead."""
        for ch in self.channels:
            self.info(ch).pop("bin_m", None)
            self.info(ch).pop("start_m", None)

    def calibrate(self, bin_m: float, start_m: float, channel: int | None = None) -> None:
        """Remember where the bins lie along the fibre: one channel's, or every channel's."""
        for ch in self.channels if channel is None else [channel]:
            self.info(ch).update(bin_m=bin_m, start_m=start_m)
        (self.path / _META).write_text(json.dumps(self.meta, indent=1))

    def _chunk(self, name: str) -> dict:
        if name not in self._loaded:
            if len(self._loaded) >= 3:
                self._loaded.pop(next(iter(self._loaded)))
            with np.load(self.path / name) as z:
                self._loaded[name] = {k: z[k] for k in z.files}
        return self._loaded[name]

    def info(self, channel: int) -> dict:
        return self.meta["channels"][str(channel)]

    def span(self, channel: int) -> tuple[float, float]:
        chunks = self.info(channel)["chunks"]
        return chunks[0]["t0"], chunks[-1]["t1"]

    def window(self, channel: int, t0: float, t1: float, bins: slice = slice(None),
               sigma: bool = True) -> tuple[np.ndarray, np.ndarray]:
        """Lines between two times: (values, times). In sigma above the floor unless `sigma` is off."""
        parts, times = [], []
        for c in self.info(channel)["chunks"]:
            if c["t1"] < t0 or c["t0"] > t1:
                continue
            z = self._chunk(c["file"])
            lo, hi = np.searchsorted(z["t"], t0, "left"), np.searchsorted(z["t"], t1, "right")
            v = z["values"][lo:hi, bins].astype(np.float32)
            parts.append((v - z["floor"][bins]) / z["noise"][bins] if sigma else v)
            times.append(z["t"][lo:hi])
        if not parts:
            return np.zeros((0, len(range(*bins.indices(self.info(channel)["bins"])))), np.float32), np.zeros(0)
        return np.vstack(parts), np.concatenate(times)


class Store:
    """Collects decoded lines and writes them out chunk by chunk."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)
        self.meta = {"channels": {}}
        self._open: dict[int, list[Line]] = {}
        self._stats: dict[int, tuple] = {}

    def add(self, line: Line) -> None:
        held = self._open.setdefault(line.channel, [])
        if held and (line.t - held[0].t >= CHUNK_SECONDS or len(line.values) != len(held[0].values)):
            self._flush(line.channel)
        self._open[line.channel].append(line)

    def _flush(self, channel: int) -> None:
        held, self._open[channel] = self._open[channel], []
        if not held:
            return
        values = np.vstack([l.values for l in held])
        t = np.array([l.t for l in held])
        if len(held) >= 40 or channel not in self._stats:      # a short tail borrows the chunk before it
            self._stats[channel] = noise_floor(values)
        floor, noise = self._stats[channel]
        info = self.meta["channels"].setdefault(str(channel), {"bins": values.shape[1], "chunks": []})
        if held[0].bin_m and "said" not in info:               # the frames' own word on where their bins lie
            info.update(bin_m=held[0].bin_m, start_m=held[0].start_m or 0.0, said=[held[0].bin_m, held[0].start_m or 0.0])
        name = f"ch{channel}-{len(info['chunks']) + 1:05d}.npz"
        np.savez(self.path / name, values=values, t=t, rx=np.array([l.rx for l in held]), floor=floor, noise=noise)
        info["chunks"].append({"file": name, "t0": float(t[0]), "t1": float(t[-1]), "lines": len(held)})

    def close(self) -> Waterfall:
        for channel in list(self._open):
            self._flush(channel)
        if not self.meta["channels"]:
            raise ValueError("no signal lines were decoded; check the layout against the probe's picture")
        for info in self.meta["channels"].values():
            lines = sum(c["lines"] for c in info["chunks"])
            info["rate"] = (lines - 1) / max(info["chunks"][-1]["t1"] - info["chunks"][0]["t0"], 1e-9)
        (self.path / _META).write_text(json.dumps(self.meta, indent=1))
        return Waterfall(self.path)


def decode(recording: Recording, layout: Layout, out) -> Waterfall:
    store = Store(out)
    for line in layout.lines(recording.frames()):
        store.add(line)
    return store.close()


def picture(wf: Waterfall, path, channel: int | None = None, t0: float | None = None, t1: float | None = None,
            km: tuple[float, float] | None = None, marks=()) -> Path:
    """Draw a window of the waterfall. `marks` are (time, metres, label) to ring, such as alarms."""
    os.environ.setdefault("MPLCONFIGDIR", os.path.join(tempfile.gettempdir(), "pids-matplotlib"))
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    channel = wf.channels[0] if channel is None else channel
    first, last = wf.span(channel)
    t0, t1 = first if t0 is None else t0, last if t1 is None else t1
    z, t = wf.window(channel, t0, t1)
    bin_m, start_m = wf.scale(channel)
    scale, origin = (bin_m / 1000.0, start_m / 1000.0) if bin_m else (1.0, 0.0)
    b0, b1 = 0, z.shape[1]
    if km and bin_m:
        b0, b1 = sorted(max(0, min(z.shape[1], int((k - origin) / scale))) for k in km)
    z = z[:, b0:b1]
    rows, cols = max(1, len(z) // 1200), max(1, z.shape[1] // 1600)     # keep the peaks when shrinking
    z = z[: len(z) // rows * rows, : z.shape[1] // cols * cols]
    z = z.reshape(len(z) // rows, rows, -1, cols).max(axis=(1, 3))
    fig, ax = plt.subplots(figsize=(14, 7), dpi=110)
    extent = [origin + b0 * scale, origin + b1 * scale, (t1 - t0) / 60.0, 0.0]
    shown = ax.imshow(z, aspect="auto", cmap="turbo", vmin=0, vmax=20, extent=extent, interpolation="nearest")
    for when, metres, label in marks:
        if t0 <= when <= t1:
            x = metres / 1000.0 if bin_m else metres
            ax.plot(x, (when - t0) / 60.0, "o", ms=11, mfc="none", mec="white", mew=1.5)
            ax.annotate(label, (x, (when - t0) / 60.0), color="white", fontsize=8, xytext=(7, -3),
                        textcoords="offset points")
    ax.set_xlabel("chainage, km" if bin_m else "distance bin (not yet calibrated)")
    ax.set_ylabel("minutes from the start of the window")
    ax.set_title(f"Channel {channel}")
    fig.colorbar(shown, ax=ax, label="times the usual noise", pad=0.01)
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)
    return Path(path)
