"""Line the alarm list up with the recorded signal.

For every alarm that falls inside the recording, cut the signal before it and around its
place (a clip), and measure how long before the alarm the signal began and how far its
peak sits from the reported distance. If a channel's bins have no metres yet, they are
fitted here from that channel's alarms. The stream's own events (what the controller itself
said it saw, and where) are listed beside each alarm they fall near.
"""

from __future__ import annotations

import csv
import dataclasses
from collections import Counter
import datetime as dt
import json
from pathlib import Path

import numpy as np

from .alarms import Alarm
from .features import THRESHOLD
from .waterfall import Waterfall

BEFORE, AFTER, HALF_M = 60.0, 0.0, 250.0   # a verdict may use only what was seen up to the alarm
PEAKS = 6                                  # rises considered per alarm when fitting the distance scale
BEAT_CHANCE = 1.5                          # a fit must explain this many times the alarms a wrong one can


def clip(wf: Waterfall, channel: int, t: float, pos_m: float, before: float = BEFORE, after: float = AFTER,
         half_m: float = HALF_M):
    """The signal around one alarm, or None if the recording does not cover it."""
    if channel not in wf.channels or wf.scale(channel)[0] is None:
        return None
    first, last = wf.span(channel)
    if t - before < first or t + after > last:
        return None
    bin_m, start_m = wf.scale(channel)
    centre, half = (pos_m - start_m) / bin_m, half_m / abs(bin_m)
    bins = slice(max(0, int(centre - half)), max(0, int(centre + half) + 1))
    z, _ = wf.window(channel, t - before, t + after, bins)
    return z if z.size else None


def calibrate(wf: Waterfall, channel: int, alarms: list[Alarm], tries: int = 4000,
              seed: int = 0) -> tuple[float, float, float, float]:
    """Fit one channel's metres per bin and its bin 0's chainage.

    Each alarm should show a rise in the signal somewhere at its time. Two alarms and their
    rises fix a line from bin to chainage; the line most alarms agree with is the fit. Its
    slope is negative when the fibre runs against the chainage. On a busy fibre only a third
    of alarms may agree, so the fit is held against chance instead of a fixed share: the
    same search over the alarms with their places shuffled. Returns the slope, the start,
    the share of alarms that agree and the share chance reached.
    """
    first, last = wf.span(channel)
    points = []                                              # (reported metres, bins where signal has just risen)
    for a in [a for a in alarms if a.channel == channel and first + 100 <= a.t <= last - 30][:300]:
        z, t = wf.window(channel, a.t - 100, a.t + 30)         # hindsight is allowed here: this is a one-off fit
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
        raise ValueError(f"channel {channel}: too few alarms with a visible signal to fit its distance scale")
    pos = np.array([p[0] for p in points])
    bins = np.array([p[1] for p in points], float)
    rng = np.random.default_rng(seed)
    agreeing, slope, start = _search(pos, bins, rng, tries)
    chance = max(_search(rng.permutation(pos), bins, rng, tries)[0] for _ in range(2))
    if agreeing < max(6, BEAT_CHANCE * chance):
        raise ValueError(f"channel {channel}: its alarms do not agree on a distance scale "
                         f"({agreeing} of {len(pos)} at best, {chance} by chance)")
    return slope, start, agreeing / len(pos), chance / len(pos)


def _search(pos: np.ndarray, bins: np.ndarray, rng, tries: int) -> tuple[int, float, float]:
    """The line from bin to chainage that most alarms agree with: (how many, slope, start)."""
    def agree(slope, start):
        return (np.abs(bins * slope + start - pos[:, None]) < max(30.0, 5 * abs(slope))).any(axis=1)

    def refit(slope, start):                                 # least squares over the rises that agree
        ok = agree(slope, start)
        near = np.abs(bins * slope + start - pos[:, None]).argmin(axis=1)
        return np.polyfit(bins[ok, near[ok]], pos[ok], 1) if ok.sum() >= 2 else (slope, start)

    best = (0, 0.0, 0.0)
    for _ in range(tries):
        i, j = rng.choice(len(pos), 2, replace=False)
        bi, bj = bins[i, rng.integers(PEAKS)], bins[j, rng.integers(PEAKS)]
        if bi < 0 or bj < 0 or abs(bj - bi) < 50:
            continue
        slope = (pos[j] - pos[i]) / (bj - bi)
        if 0.05 <= abs(slope) <= 200 and agree(slope, pos[i] - bi * slope).sum() > best[0]:
            slope, start = refit(*refit(slope, pos[i] - bi * slope))
            best = (int(agree(slope, start).sum()), float(slope), float(start))
    return best


def read(recording, out, layout=None) -> tuple[Waterfall, list[dict]]:
    """A recording made ready to match: its format worked out (unless a layout is given), its signal decoded
    into `out`/waterfall, and its own events read. The layout used is saved as `out`/layout.json."""
    from . import messages, probe, waterfall
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    layout = layout or probe.probe(recording)[0]
    layout.save(out / "layout.json")
    wf = waterfall.decode(recording, layout, out / "waterfall")
    clock = next(((f.get("scale", 1.0), f.get("add", 0.0)) for f in layout.fields if f["role"] == "time"), (1.0, 0.0))
    return wf, messages.events(recording, *clock)


def _along(wf: Waterfall, channel: int, pos_m: float) -> float:
    """An alarm's place as the frames measure distance, for a channel whose scale was fitted to the alarms."""
    said, (bin_m, start_m) = wf.said(channel), wf.scale(channel)
    return (pos_m - start_m) / bin_m * said[0] + said[1] if said and bin_m else pos_m


def match(wf: Waterfall, alarms: list[Alarm], out, before: float = BEFORE, after: float = AFTER,
          half_m: float = HALF_M, clock_offset: float = 0.0, events: list[dict] = ()) -> dict:
    """Write a clip per alarm and matches.csv; returns the summary also saved as match.json.

    `clock_offset` is how far the alarm list's clock runs ahead of the signal's, in seconds.
    `events` are the stream's own (messages.events): those on an alarm's channel, within
    `half_m` of it and from `before` seconds before it to 30 after, go in alarm_events.csv.
    """
    if not alarms:
        raise ValueError("the alarm list is empty")
    out = Path(out)
    (out / "clips").mkdir(parents=True, exist_ok=True)
    summary = {"before_s": before, "after_s": after, "half_m": half_m, "clock_offset_s": clock_offset, "fit": {}}
    shifted = [dataclasses.replace(a, t=a.t - clock_offset) for a in alarms]
    for ch in wf.channels:
        if wf.scale(ch)[0] is None:
            try:
                bin_m, start_m, share, chance = calibrate(wf, ch, shifted)
            except ValueError as e:
                summary["fit"][str(ch)] = f"{e}; its alarms are left out. Give --bin-m and --start-m if known"
                continue
            wf.calibrate(bin_m, start_m, ch)
            summary["fit"][str(ch)] = {"bin_m": round(bin_m, 4), "start_m": round(start_m, 1),
                                       "agreeing": round(share, 2), "by_chance": round(chance, 2)}
    rows, leads, misses, linked = [], [], [], []
    by_channel = {}
    for e in sorted(events, key=lambda e: e["t"]):
        by_channel.setdefault(e["channel"], []).append(e)
    when = {ch: np.array([e["t"] for e in es]) for ch, es in by_channel.items()}
    for n, a in enumerate(alarms):
        t = a.t - clock_offset
        z = clip(wf, a.channel, t, a.pos_m, before, after, half_m)
        if z is None:
            continue
        rate, bin_m = wf.info(a.channel)["rate"], abs(wf.scale(a.channel)[0])
        e = np.clip(z - THRESHOLD, 0, None)
        per_line, per_bin = e.sum(axis=1), e.sum(axis=0)
        seen = per_line.max() > 0
        lead = (len(z) - int(np.argmax(per_line > 0.2 * per_line.max()))) / rate - after if seen else None
        miss = (int(np.argmax(per_bin)) - (z.shape[1] - 1) / 2) * bin_m if seen else None
        name = f"clips/{n:06d}.npy"
        np.save(out / name, z.astype(np.float16))
        near = []
        for ch in {a.channel, 0} & set(by_channel):           # 0: events that name no channel
            lo, hi = np.searchsorted(when[ch], [t - before, t + max(after, 30.0)])
            place = _along(wf, a.channel, a.pos_m)
            near += [e for e in by_channel[ch][lo:hi] if abs(e["pos_m"] - place) <= half_m]
        linked += [{"alarm_id": a.id, "seconds_before_alarm": f"{t - e['t']:.1f}",
                    "metres_from_alarm": f"{e['pos_m'] - _along(wf, a.channel, a.pos_m):.0f}", **e["fields"]} for e in near]
        kinds = Counter(e["what"] for e in near if e["what"])
        sure = [e["sure"] for e in near if e["sure"] is not None]
        rows.append({"clip": name, "alarm_id": a.id, "time_unix": f"{a.t:.3f}", "channel": a.channel,
                     "pos_m": f"{a.pos_m:.1f}", "type": a.type, "verdict": a.verdict, "activity": a.activity,
                     "rate": f"{rate:.4f}", "bin_m": f"{bin_m:.4f}", "lead_s": "" if lead is None else f"{lead:.1f}",
                     "peak_offset_m": "" if miss is None else f"{miss:.0f}", "peak_sigma": f"{float(z.max()):.1f}",
                     "events": len(near), "event_kinds": "; ".join(f"{k} x{n}" for k, n in kinds.most_common()),
                     "event_sure_max": f"{max(sure):.3f}" if sure else "",
                     "first_event_s": f"{t - min(e['t'] for e in near):.1f}" if near else ""})
        if seen:
            leads.append(lead)
            misses.append(abs(miss))
    if not rows:
        when = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%d %b %H:%M UTC")
        spans = "; ".join(f"channel {c} {when(wf.span(c)[0])} to {when(wf.span(c)[1])}" for c in wf.channels)
        named = sorted({a.channel for a in alarms})
        raise ValueError(f"no alarm falls inside the recording. The signal has {spans}. The alarms run from "
                         f"{when(shifted[0].t)} to {when(shifted[-1].t)} on channels {named}. If the channel "
                         "numbers differ, set the layout's \"channel\" (or \"add\" on its channel field) and decode again. "
                         + " ".join(f"Channel {c}: {f}." for c, f in summary["fit"].items() if isinstance(f, str)))
    with open(out / "matches.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    if linked:
        with open(out / "alarm_events.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for r in linked for k in r)))
            w.writeheader()
            w.writerows(linked)
    said = any(wf.said(c) and wf.said(c)[0] == wf.scale(c)[0] for c in wf.channels)
    if said and len(leads) < 0.3 * len(rows):
        summary["hint"] = ("Few alarms show signal at their place. The frames give distance along the fibre; if the "
                           "alarm list's place is the pipeline's chainage, name its other distance column with "
                           "--columns, or fit the scale from the alarms with --fit. Check --clock-offset too.")
    summary.update(alarms=len(alarms), inside_recording=len(rows), with_signal=len(leads), stream_events=len(events),
                   with_events=sum(r["events"] > 0 for r in rows),
                   scale={str(c): dict(zip(("bin_m", "start_m"), wf.scale(c))) for c in wf.channels if wf.scale(c)[0]})
    if leads:
        summary.update(lead_s_median=round(float(np.median(leads)), 1), lead_s_shortest=round(float(min(leads)), 1),
                       peak_offset_m_median=round(float(np.median(misses)), 0),
                       signal_reaches_window_start=round(float(np.mean(np.array(leads) >= before - 1)), 2))
    (out / "match.json").write_text(json.dumps(summary, indent=1))
    return summary
