"""The fallback: recover a waterfall from pictures of the screen that shows it.

Used when the stream cannot be reached from the desktop. Colours are turned back into
numbers through the display's own colour bar (or a named colour scale), and successive
pictures of a scrolling waterfall are stitched so each line of time appears once.
It loses detail: the screen shows a handful of fibre bins per pixel, in 256 shades.
"""

from __future__ import annotations

import io

import numpy as np

from .layout import Line
from .recording import IMAGE, Recording
from .waterfall import Store, Waterfall

OFF_SCALE = 30.0          # a colour this far (in RGB) from every colour on the scale is not signal


def _pixels(png: bytes) -> np.ndarray:
    from PIL import Image
    return np.asarray(Image.open(io.BytesIO(png)).convert("RGB"), np.float32)


def _crop(image: np.ndarray, box) -> np.ndarray:
    left, top, width, height = box
    return image[top:top + height, left:left + width]


def scale_from_bar(image: np.ndarray, bar) -> np.ndarray:
    """The colours of a colour bar, lowest value first (left of a wide bar, bottom of a tall one)."""
    strip = _crop(image, bar)
    if strip.shape[1] >= strip.shape[0]:
        return strip.mean(axis=0)
    return strip.mean(axis=1)[::-1]


def scale_from_name(name: str) -> np.ndarray:
    import matplotlib
    return matplotlib.colormaps[name](np.linspace(0, 1, 256))[:, :3].astype(np.float32) * 255


def to_values(image: np.ndarray, scale: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Each pixel's place along the colour scale, 0 to 1, and whether its colour is on the scale at all."""
    from scipy.spatial import cKDTree
    distance, nearest = cKDTree(scale).query(image.reshape(-1, 3))
    shape = image.shape[:2]
    return (nearest / (len(scale) - 1)).reshape(shape).astype(np.float32), (distance < OFF_SCALE).reshape(shape)


def _scroll(a: np.ndarray, b: np.ndarray) -> int:
    """Rows the picture moved between two captures: positive when new lines enter at the top."""
    rows = len(a)
    cols = a.shape[1] // 64 * 64
    sa, sb = (x[:, :cols].reshape(rows, 64, -1).mean(axis=2) for x in (a, b))     # a short signature per row
    best = (np.abs(sa - sb).mean(), 0)
    for s in range(1, rows // 2):
        best = min(best, (np.abs(sa[:-s] - sb[s:]).mean(), s), (np.abs(sa[s:] - sb[:-s]).mean(), -s))
    return best[1]


def decode(recording: Recording, out, box=None, colorbar=None, cmap: str | None = None, channel: int = 1) -> Waterfall:
    """Turn a screen recording into a waterfall. `box` and `colorbar` are left, top, width, height."""
    if not colorbar and not cmap:
        raise ValueError("give the colour bar's place on screen (--colorbar) or the colour scale's name (--cmap)")
    store, scale, last, last_t = Store(out), None, None, None
    captures, speeds = [], []                                   # (time, values, rows that are signal, rows moved)
    for frame in recording.frames(IMAGE):
        image = _pixels(frame.data)
        if scale is None:
            scale = scale_from_bar(image, colorbar) if colorbar else scale_from_name(cmap)
        values, on_scale = to_values(_crop(image, box) if box else image, scale)
        moved = None if last is None else _scroll(last, values)
        if moved == 0:
            continue                                            # nothing new since the last picture
        if moved:
            speeds.append(abs(moved) / (frame.t - last_t))
        captures.append((frame.t, values, on_scale.mean(axis=1) > 0.5, moved))
        last, last_t = values, frame.t
    if not speeds:
        raise ValueError("the pictures never scroll; is the box on the waterfall, and was it running?")
    speed = float(np.median(speeds))
    newest_on_top = sum(c[3] for c in captures[1:]) > 0
    for t, values, signal, moved in captures:
        fresh = len(values) if moved is None else abs(moved)       # the first picture is new in full
        new = (lambda x: x[:fresh][::-1]) if newest_on_top else (lambda x: x[len(x) - fresh:])
        for i, (row, real) in enumerate(zip(new(values), new(signal))):   # oldest first; the last is as new as the picture
            when = t - (fresh - 1 - i) / speed
            if real:                                                # an empty or covered row is not a line of signal
                store.add(Line(when, when, channel, row))
    return store.close()
