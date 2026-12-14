"""The fallback: recover a waterfall from pictures of the screen that shows it.

Used when the stream cannot be reached from the desktop. Colours are turned back into
numbers through the display's own colour bar (or a named colour scale), and successive
pictures of a scrolling waterfall are stitched so each line of time appears once.
It loses detail: the screen shows a handful of fibre bins per pixel, in 256 shades.
"""

from __future__ import annotations

import io
from pathlib import Path

import numpy as np

from .layout import Line
from .recording import IMAGE, Recording
from .waterfall import Store, Waterfall

OFF_SCALE = 30.0          # a colour this far (in RGB) from every colour on the scale is not signal


def _pixels(png: bytes) -> np.ndarray:
    from PIL import Image
    return np.asarray(Image.open(io.BytesIO(png)).convert("RGB"))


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


def _rows(image: np.ndarray) -> np.ndarray:
    """A short signature of each row of pixels, enough to tell how far a picture has scrolled."""
    cols = image.shape[1] // 16 * 16
    return image[:, :cols].reshape(len(image), 16, -1, 3).mean(axis=2).reshape(len(image), -1)


def _scroll(a: np.ndarray, b: np.ndarray) -> int:
    """Rows the picture moved between two signatures: positive when new lines enter at the top."""
    best = (np.abs(a - b).mean(), 0)
    for s in range(1, len(a) // 2):
        best = min(best, (np.abs(a[:-s] - b[s:]).mean(), s), (np.abs(a[s:] - b[:-s]).mean(), -s))
    return best[1]


def decode(recording: Recording, out, box=None, colorbar=None, cmap: str | None = None, channel: int = 1,
           sideways: bool = False) -> Waterfall:
    """Turn a screen recording into a waterfall. `box` and `colorbar` are left, top, width, height.

    `sideways` is for a display whose time runs across and distance down. Only the rows new
    to each picture are turned into numbers, and they are written as they are met, so a day
    of pictures costs no more memory than a minute.
    """
    if not colorbar and not cmap:
        first = next(recording.frames(IMAGE), None)
        if first is None:
            raise ValueError("the recording holds no screen pictures")
        Path(out).mkdir(parents=True, exist_ok=True)
        (Path(out) / "first_picture.png").write_bytes(first.data)
        raise ValueError(f"saved {Path(out) / 'first_picture.png'}. Open it in Paint, which shows the pixel under "
                         "the pointer, and read the corners of the waterfall and of its colour bar. Then give "
                         "--box and --colorbar as left,top,width,height (or --cmap if there is no bar)")
    store, scale = Store(out), None
    first = last = None                                         # the first picture, kept until the next shows which way it scrolls

    def add(rows: np.ndarray, newest: float, step: float) -> None:
        """Rows oldest first, the last as new as its picture, `step` seconds apart."""
        values, on_scale = to_values(rows, scale)
        for i, (row, real) in enumerate(zip(values, on_scale.mean(axis=1) > 0.5)):
            when = newest - (len(rows) - 1 - i) * step
            if real:                                            # an empty or covered row is not a line of signal
                store.add(Line(when, when, channel, row))

    for frame in recording.frames(IMAGE):
        image = _pixels(frame.data)
        if scale is None:
            scale = scale_from_bar(image, colorbar) if colorbar else scale_from_name(cmap)
        image = _crop(image, box) if box else image
        if sideways:
            image = image.transpose(1, 0, 2)                    # time down, distance across, like any other
        rows = _rows(image)
        moved = _scroll(last[1], rows) if last else None
        if moved == 0:
            continue                                            # nothing new since the last picture
        if moved:
            step = (frame.t - last[0]) / abs(moved)
            oldest_first = (lambda x, n: x[:n][::-1]) if moved > 0 else (lambda x, n: x[len(x) - n:])
            if first is not None:
                add(oldest_first(first, len(first)), last[0], step)
                first = None
            add(oldest_first(image, abs(moved)), frame.t, step)
        else:
            first = image
        last = (frame.t, rows)
    if first is not None or last is None:
        raise ValueError("the pictures never scroll; is the box on the waterfall, and was it running?")
    return store.close()
