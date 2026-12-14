"""Line the alarm list up with the recorded signal.

For every alarm that falls inside the recording, cut the signal before it and around its
place (a clip), and measure how long before the alarm the signal began and how far its
peak sits from the reported distance. If the waterfall's bins have no metres yet, they are
fitted here from the alarms themselves.
"""

from __future__ import annotations

import csv
import dataclasses
import json
from pathlib import Path

import numpy as np

from .alarms import Alarm
from .features import THRESHOLD
from .waterfall import Waterfall

BEFORE, AFTER, HALF_M = 60.0, 0.0, 250.0   # a verdict may use only what was seen up to the alarm
PEAKS = 6                                  # rises considered per alarm when fitting the distance scale


def clip(wf: Waterfall, channel: int, t: float, pos_m: float, before: float = BEFORE, after: float = AFTER,
         half_m: float = HALF_M):
    """The signal around one alarm, or None if the recording does not cover it."""
    if channel not in wf.channels:
        return None
    first, last = wf.span(channel)
    if t - before < first or t + after > last:
        return None
    centre, half = (pos_m - wf.start_m) / wf.bin_m, half_m / wf.bin_m
    bins = slice(max(0, int(centre - half)), max(0, int(centre + half) + 1))
    z, _ = wf.window(channel, t - before, t + after, bins)
    return z if z.size else None


def calibrate(wf: Waterfall, alarms: list[Alarm], tries: int = 4000, seed: int = 0) -> tuple[float, float, float]:
    """Fit metres per bin and the first bin's distance; returns them and the share of alarms that agree.

    Each alarm should show a rise in the signal somewhere at its time. Two alarms and their
    rises fix a line from bin to distance; the line most alarms agree with is the fit.
    """
    points = []                                              # (reported metres, bins where signal has just risen)
    for a in alarms[:300]:
        if a.channel not in wf.channels or not (wf.span(a.channel)[0] + 100 <= a.t <= wf.span(a.channel)[1] - 30):
            continue
        z, t = wf.window(a.channel, a.t - 100, a.t + 30)       # hindsight is allowed here: this is a one-off fit
        e = np.clip(z - THRESHOLD, 0, None)
        recent = t >= a.t - 15                               # what began around the alarm, not what ran all along
        rise = np.clip(e[recent].mean(axis=0) - e[~recent].mean(axis=0), 0, None)
        rise = np.convolve(rise, np.ones(5), "same")
        peaks = []
        for _ in range(PEAKS):
            b = int(np.argmax(rise))
            if rise[b] <= 0:
                break
            peaks.append(b)
            wide = np.flatnonzero(rise < 0.1 * rise[b])     # clear the whole rise, so a wide one counts once
            lo, hi = wide[wide < b].max(initial=-1), wide[wide > b].min(initial=len(rise))
            rise[max(0, lo - 10):hi + 10] = 0
        if peaks:
            points.append((a.pos_m, peaks + [-10 ** 9] * (PEAKS - len(peaks))))
    if len(points) < 6:
        raise ValueError("too few alarms with a visible signal to fit the distance scale; give --bin-m and --start-m")
    pos = np.array([p[0] for p in points])
    bins = np.array([p[1] for p in points], float)
    rng = np.random.default_rng(seed)
    best = (0, 0.0, 0.0)
    for _ in range(tries):
        i, j = rng.choice(len(points), 2, replace=False)
        bi, bj = bins[i, rng.integers(PEAKS)], bins[j, rng.integers(PEAKS)]
        if bi < 0 or bj < 0 or abs(bj - bi) < 50:
            continue
        slope = (pos[j] - pos[i]) / (bj - bi)
        if not 0.05 <= slope <= 200:
            continue
        start = pos[i] - bi * slope
        agree = (np.abs(bins * slope + start - pos[:, None]) < max(30.0, 5 * slope)).any(axis=1)
        if agree.sum() > best[0]:
            near = np.abs(bins * slope + start - pos[:, None]).argmin(axis=1)
            fit = np.polyfit(bins[agree, near[agree]], pos[agree], 1)
            best = (int(agree.sum()), float(fit[0]), float(fit[1]))
    if best[0] < max(6, 0.3 * len(points)):
        raise ValueError("the alarms do not agree on a distance scale; give --bin-m and --start-m")
    return best[1], best[2], best[0] / len(points)


def match(wf: Waterfall, alarms: list[Alarm], out, before: float = BEFORE, after: float = AFTER,
          half_m: float = HALF_M, clock_offset: float = 0.0) -> dict:
    """Write a clip per alarm and matches.csv; returns the summary also saved as match.json.

    `clock_offset` is how far the alarm list's clock runs ahead of the signal's, in seconds.
    """
    out = Path(out)
    (out / "clips").mkdir(parents=True, exist_ok=True)
    summary = {"before_s": before, "after_s": after, "half_m": half_m, "clock_offset_s": clock_offset}
    if wf.bin_m is None:
        shifted = [dataclasses.replace(a, t=a.t - clock_offset) for a in alarms]
        bin_m, start_m, share = calibrate(wf, shifted)
        wf.calibrate(bin_m, start_m)
        summary["calibration"] = {"bin_m": round(bin_m, 4), "start_m": round(start_m, 1), "agreeing": round(share, 2)}
    rows, leads, misses = [], [], []
    for n, a in enumerate(alarms):
        t = a.t - clock_offset
        z = clip(wf, a.channel, t, a.pos_m, before, after, half_m)
        if z is None:
            continue
        rate = wf.info(a.channel)["rate"]
        e = np.clip(z - THRESHOLD, 0, None)
        per_line, per_bin = e.sum(axis=1), e.sum(axis=0)
        seen = per_line.max() > 0
        lead = (len(z) - int(np.argmax(per_line > 0.2 * per_line.max()))) / rate - after if seen else None
        miss = (int(np.argmax(per_bin)) - (z.shape[1] - 1) / 2) * wf.bin_m if seen else None
        name = f"clips/{n:06d}.npy"
        np.save(out / name, z.astype(np.float16))
        rows.append({"clip": name, "alarm_id": a.id, "time_unix": f"{a.t:.3f}", "channel": a.channel,
                     "pos_m": f"{a.pos_m:.1f}", "type": a.type, "verdict": a.verdict, "activity": a.activity,
                     "rate": f"{rate:.4f}", "lead_s": "" if lead is None else f"{lead:.1f}",
                     "peak_offset_m": "" if miss is None else f"{miss:.0f}"})
        if seen:
            leads.append(lead)
            misses.append(abs(miss))
    if not rows:
        raise ValueError("no alarm falls inside the recording; is the alarm list from the same hours, "
                         "and are the channel numbers the same?")
    with open(out / "matches.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    summary.update(alarms=len(alarms), inside_recording=len(rows), with_signal=len(leads), bin_m=wf.bin_m)
    if leads:
        summary.update(lead_s_median=round(float(np.median(leads)), 1), lead_s_shortest=round(float(min(leads)), 1),
                       peak_offset_m_median=round(float(np.median(misses)), 0),
                       signal_reaches_window_start=round(float(np.mean(np.array(leads) >= before - 1)), 2))
    (out / "match.json").write_text(json.dumps(summary, indent=1))
    return summary
