"""Verdicts as alarms arrive: the running form of everything else.

It reads the signal stream into a short memory, and the moment an alarm arrives (a message
on the stream, or a new row in the alarm export) judges the signal that led up to it.
Nothing is sent to the PIDS and no alarm is acknowledged or hidden: the verdict is written
beside the alarm, in a file of its own.
"""

from __future__ import annotations

import csv
import json
import os
import time
from pathlib import Path

import numpy as np

from . import alarms as alarm_lists
from . import say
from .layout import Layout
from .model import Verdict, judge
from .record import stream
from .recording import IMAGE, TEXT, Frame
from .waterfall import noise_floor

MEMORY_LINES = 4096       # per channel; at four lines a second, seventeen minutes
FLOOR_EVERY = 30.0        # seconds between fresh noise-floor estimates


class Memory:
    """The most recent lines of one channel, with their noise floor."""

    def __init__(self, bins: int, dtype):
        self.values = np.zeros((MEMORY_LINES, bins), dtype)
        self.t = np.full(MEMORY_LINES, -np.inf)
        self.n = 0
        self.floor = self.noise = None
        self._at = -np.inf

    def add(self, t: float, values: np.ndarray) -> None:
        if len(values) != self.values.shape[1]:
            return
        i = self.n % MEMORY_LINES
        self.values[i], self.t[i] = values, t
        self.n += 1
        if t - self._at >= FLOOR_EVERY or self.n == 40:
            self.floor, self.noise = noise_floor(self.values[:min(self.n, MEMORY_LINES)])
            self._at = t

    @property
    def rate(self) -> float:
        held = np.sort(self.t[:min(self.n, MEMORY_LINES)])
        return (len(held) - 1) / max(held[-1] - held[0], 1e-9) if len(held) > 1 else 0.0

    def before(self, seconds: float, bins: slice) -> np.ndarray:
        """The last `seconds` of signal, oldest first, in sigma above the floor."""
        if self.floor is None:
            return np.zeros((0, 0), np.float32)
        order = np.argsort(self.t)
        keep = order[self.t[order] >= self.t[order[-1]] - seconds]
        return (self.values[keep, bins].astype(np.float32) - self.floor[bins]) / self.noise[bins]


def live(source: str, layout: Layout, model: dict, out, seconds: float | None = None, alarms_file=None,
         alarm_how: dict | None = None, say=say, **how) -> list[dict]:
    """Run until `seconds` pass or Ctrl-C. Returns the verdicts given, also appended to verdicts.csv.

    `alarm_how` reads the alarms (zone_hours, unit, month_first, columns), as for alarms.load.
    """
    alarm_how = alarm_how or {}
    on_stream = {k: v for k, v in alarm_how.items() if k != "columns"}   # a column map names the export's columns
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    memory: dict[int, Memory] = {}
    readers: dict[tuple, alarm_lists.Reader] = {}
    seen, given = set(), []
    clip = model["clip"]
    new_file = not (out / "verdicts.csv").exists()
    sheet = open(out / "verdicts.csv", "a", newline="", encoding="utf-8")
    writer = csv.writer(sheet)
    if new_file:
        writer.writerow(["judged_at", "alarm_id", "channel", "pos_m", "pids_type", "verdict", "activity", "genuine",
                         "reason", "ms_to_verdict"])

    def new(alarm: alarm_lists.Alarm) -> bool:
        key = alarm.id or (alarm.t, alarm.channel, alarm.pos_m)     # an export may carry no alarm number
        return key not in seen and not seen.add(key)

    def decide(alarm: alarm_lists.Alarm, arrived: float) -> None:
        if not new(alarm):
            return
        m, scale = memory.get(alarm.channel), model["scale"].get(str(alarm.channel))
        if m is None or m.floor is None or scale is None:
            v = Verdict("unsure", "", 1.0, "no signal held for this channel, or no distance scale for it; kept")
        else:
            bin_m = scale["bin_m"]
            centre, half = (alarm.pos_m - scale["start_m"]) / bin_m, clip["half_m"] / abs(bin_m)
            z = m.before(clip["before_s"], slice(max(0, int(centre - half)), max(0, int(centre + half) + 1)))
            v = judge(model, z, m.rate, abs(bin_m))
        ms = (time.perf_counter() - arrived) * 1000
        row = {"judged_at": time.time(), "alarm_id": alarm.id, "channel": alarm.channel, "pos_m": round(alarm.pos_m, 1),
               "pids_type": alarm.type, "verdict": v.label, "activity": v.activity, "genuine": round(v.genuine, 2),
               "reason": v.reason, "ms_to_verdict": round(ms, 1)}
        given.append(row)
        writer.writerow(row.values())
        sheet.flush()
        say(f"alarm {alarm.id} ch{alarm.channel} km {alarm.pos_m / 1000:.3f}: {v.label.upper()}, {v.genuine:.0%} genuine"
            f"{', looks like ' + v.activity if v.activity else ''}; {v.reason} [{ms:.0f} ms]")

    def frames():
        checked, read = 0.0, None                                 # when the export was last looked at, and its state then
        for item in stream(source, seconds, say, **how):
            arrived = time.perf_counter()
            if alarms_file and arrived - checked >= 1.0:          # looked at once a second, read when it has changed
                checked = arrived
                try:
                    state = os.stat(alarms_file)
                    if (state.st_size, state.st_mtime_ns) != read:
                        for a in alarm_lists.load(alarms_file, **alarm_how)[0]:    # rows there at the start did not just arrive
                            new(a) if read is None else decide(a, arrived)
                        read = (state.st_size, state.st_mtime_ns)
                except (OSError, ValueError):
                    pass
            if not item or item[0] == IMAGE:
                continue
            kind, data = item
            if kind == TEXT and len(data) < 8192:                 # small JSON may be an alarm
                try:
                    doc = json.loads(data)
                    reader = readers.setdefault(tuple(doc), alarm_lists.Reader(list(doc), **on_stream))
                    if reader.usable:
                        decide(reader(doc), arrived)
                        continue
                except (ValueError, TypeError, AttributeError):
                    pass
            yield Frame(time.time(), kind, data)

    try:
        for line in layout.lines(frames()):
            if line.channel not in memory:
                memory[line.channel] = Memory(len(line.values), line.values.dtype)
            memory[line.channel].add(line.t, line.values)
    except KeyboardInterrupt:
        pass
    finally:
        sheet.close()
    return given
