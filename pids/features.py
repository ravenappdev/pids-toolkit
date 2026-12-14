"""What a clip of signal looks like, in numbers a person can check against the picture.

A clip is a small window of the waterfall around an alarm, in sigma above the noise floor:
time down, distance across. Digging is strikes that repeat at one spot; a vehicle is a
streak that travels; a pump is steady and narrow; a train is wide and brief.
"""

from __future__ import annotations

import numpy as np

NAMES = ("energy", "peak", "width_m", "active_s", "duty", "speed_m_s", "straightness",
         "strikes_per_s", "strike_evenness", "crest", "rise_s")
THRESHOLD = 3.0   # sigma: below this a value is noise


def features(z: np.ndarray, rate: float, bin_m: float) -> np.ndarray:
    """The feature vector of one clip, in the order of NAMES. A silent clip is all zeros."""
    e = np.clip(z - THRESHOLD, 0, None)
    per_line, per_bin = e.sum(axis=1), e.sum(axis=0)
    out = np.zeros(len(NAMES))
    if not len(z) or per_line.max() <= 0:
        return out
    on = per_line > 0.2 * per_line.max()
    lines = np.flatnonzero(on)
    span = lines[-1] - lines[0] + 1
    out[0] = np.log10(1 + e.sum())
    out[1] = np.log10(1 + z.max())
    out[2] = (per_bin > 0.2 * per_bin.max()).sum() * bin_m
    out[3] = on.sum() / rate
    out[4] = on.sum() / span

    # Does it travel? Follow the centre of the signal down the active lines.
    if len(lines) >= 5:
        centre = (e[lines] * np.arange(e.shape[1])).sum(axis=1) / per_line[lines]
        slope, _ = np.polyfit(lines, centre, 1)
        out[5] = abs(slope) * bin_m * rate
        out[6] = np.corrcoef(lines, centre)[0, 1] ** 2 if centre.std() > 0 else 0.0

    # Does it strike? Count the peaks that stand clear of their neighbours.
    a = per_line
    peaks = np.flatnonzero((a[1:-1] > a[:-2]) & (a[1:-1] >= a[2:]) & (a[1:-1] > 0.5 * a.max())) + 1
    out[7] = len(peaks) / (span / rate)
    if len(peaks) >= 3:
        gaps = np.diff(peaks)
        out[8] = max(0.0, 1.0 - gaps.std() / gaps.mean())
    out[9] = a.max() / a[on].mean()
    out[10] = (int(np.argmax(a >= 0.5 * a.max())) - lines[0]) / rate
    return out


def describe(f: np.ndarray) -> str:
    """The features in a sentence, for the reason shown beside a verdict."""
    v = dict(zip(NAMES, f))
    if v["energy"] == 0:
        return "no signal above the noise at the alarm's place"
    moving = f"moving at about {v['speed_m_s']:.0f} m/s" if v["speed_m_s"] >= 0.5 and v["straightness"] > 0.5 \
        else "staying at one spot"
    rhythm = f"strikes about every {1 / v['strikes_per_s']:.1f} s" if v["duty"] < 0.6 and v["strikes_per_s"] > 0.1 \
        else "a steady signal"
    return f"{rhythm}, {v['width_m']:.0f} m wide, {moving}, active for {v['active_s']:.0f} s"
