"""Pair an alarm export with the feed's own log, by place and time.

The feed is live. The export may write an alarm minutes later, on another clock, and may leave
some out. So nothing is assumed: the feed's event messages are gathered into tracks (one thing
on the fibre, by its track id or by staying at one place), the difference between the two
clocks is measured from the pairs themselves, each alarm takes the track at its place that
agrees best in time, and what the feed showed with no alarm in the export is listed too.
The signal around each alarm is cut from the feed's signal messages into a table of its own.

The feed's log is what 'dump' writes: a folder of <kind>.jsonl, one JSON message a line.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import re
import shutil
from collections import Counter
from itertools import islice
from pathlib import Path
from typing import Iterator

import numpy as np

from . import say
from .alarms import Alarm
from .layout import seconds, zoneless
from .messages import CHANNEL, LONG, POSITION, SURE, TIME, WHAT, find, flat

TRACK = ("eventtrackuuid", "trackuuid", "trackid", "track")
BIN_M = ("binsize", "binm", "binsizem", "spatialresolution", "dx")
START_M = ("startingpos", "startpos", "startingposition", "startposition", "startm")
DISPLAY = ("displaytype", "display", "stream")
FEED = ("track", "feed_channel", "feed_first", "feed_last", "feed_pos_m", "feed_messages", "feed_kinds", "feed_confidence_max",
        "seconds_after_feed_first", "seconds_after_feed_last", "metres_apart")       # what a paired alarm's row adds
GAP_S = 120.0                                # events with no track id, at one place, this close in time are one track
WINDOW_S = 60.0                              # pairs whose clocks differ by the same amount, to this, agree


def logs(feed) -> list[Path]:
    feed = Path(feed)
    files = sorted(feed.glob("*.jsonl")) if feed.is_dir() else [feed]
    files = [p for p in files if p.name != "other.jsonl" and not p.name.startswith("sent_")]
    if not files or not all(p.is_file() for p in files):
        raise ValueError(f"no .jsonl in {feed}: give the folder 'dump' wrote, or one .jsonl file")
    return files


def _read(path: Path) -> Iterator[dict]:
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                doc = json.loads(line)
            except ValueError:
                continue
            if isinstance(doc, dict):
                yield doc


def _signal(doc: dict):
    """The message's long list of numbers, or None when it is not a signal message."""
    return next((v for v in doc.values() if isinstance(v, list) and len(v) > LONG), None)


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def zone_of(files: list[Path], default: float) -> float:
    """Seconds the feed's times read ahead of UTC when they name no zone: the whole half-hours they sit from
    their arrival times, or `default` (the export's zone) when the log carries no arrival times."""
    apart = []
    for path in files:
        for doc in islice(_read(path), 200):
            said, arrived = find(doc, TIME), doc.get("_received")
            if zoneless(said) and _number(arrived):
                try:
                    apart.append(seconds(said) - arrived)
                except (TypeError, ValueError):
                    pass
    return round(float(np.median(apart)) / 1800) * 1800.0 if apart else default


def when(doc: dict, zone: float):
    """The message's own time in unix seconds; its arrival time when it has none that can be read."""
    said = find(doc, TIME)
    try:
        t = seconds(said)
    except (TypeError, ValueError):
        return doc.get("_received") if _number(doc.get("_received")) else None
    while abs(t) > 1e11:                                      # milliseconds, microseconds
        t /= 1000
    return t - zone if zoneless(said) else t


def span(files: list[Path], zone: float) -> tuple[float, float]:
    """When the log begins and ends, from the first and last message of each file."""
    times = []
    for path in files:
        with open(path, "rb") as f:
            head = f.readline()
            f.seek(max(0, path.stat().st_size - (4 << 20)))
            tail = f.read().splitlines()[-1:]
        for line in [head] + tail:
            try:
                times.append(when(json.loads(line), zone))
            except (ValueError, AttributeError):
                pass
    times = [t for t in times if t is not None]
    return (min(times), max(times)) if times else (0.0, 0.0)


def tracks(files: list[Path], zone: float, within_m: float) -> list[dict]:
    """The feed's events as tracks, in time order: {"id", "channel", "first", "last", "lo", "hi", "events"}."""
    events = []
    for path in files:
        for doc in _read(path):
            pos, t = find(doc, POSITION), when(doc, zone)
            if _signal(doc) is not None or not _number(pos) or t is None:
                continue
            channel = find(doc, CHANNEL)
            events.append({"t": t, "pos": float(pos), "channel": int(channel) if _number(channel) else 0,
                           "track": str(find(doc, TRACK) or ""), "doc": doc})
    found, named, live = [], {}, []
    for e in sorted(events, key=lambda e: e["t"]):
        if e["track"]:
            tr = named.get((e["channel"], e["track"]))
        else:
            live = [x for x in live if e["t"] - x["last"] <= GAP_S]
            tr = next((x for x in live if x["channel"] == e["channel"]
                       and x["lo"] - within_m <= e["pos"] <= x["hi"] + within_m), None)
        if tr is None:
            tr = {"id": e["track"] or f"place-{len(found) + 1}", "channel": e["channel"], "first": e["t"],
                  "last": e["t"], "lo": e["pos"], "hi": e["pos"], "events": []}
            found.append(tr)
            if e["track"]:
                named[(e["channel"], e["track"])] = tr
            else:
                live.append(tr)
        tr.update(last=max(tr["last"], e["t"]), lo=min(tr["lo"], e["pos"]), hi=max(tr["hi"], e["pos"]))
        tr["events"].append(e)
    return found


def pair(alarms: list[Alarm], feed, out, within_m: float = 250.0, within_s: float = 300.0,
         clock_offset: float | None = None, zone_hours: float = 5.5, signal: bool = True, any_channel: bool = False,
         say=say) -> dict:
    """Write pairs.csv (a row per alarm), feed_only.csv (tracks with no alarm), feed_events.csv (every event
    message, with its track and alarms), signal/ (a table of signal per alarm) and pair.json, also returned.

    `clock_offset` is how far the export's clock reads ahead of the feed's, in seconds; measured when None.
    An alarm and a track agree when the alarm's time, less that, falls within `within_s` of the track's span;
    an alarm whose time, less that, is before the log begins or after it ends is not paired at all.
    `any_channel` pairs by place and time alone, for a list that numbers the fibres differently from the feed.
    """
    if not alarms:
        raise ValueError("the alarm list is empty")
    out, files = Path(out), logs(feed)
    out.mkdir(parents=True, exist_ok=True)
    local = dt.timezone(dt.timedelta(hours=zone_hours))
    stamp = lambda t: dt.datetime.fromtimestamp(t, local).strftime("%Y-%m-%d %H:%M:%S")
    zone = zone_of(files, zone_hours * 3600)
    found = tracks(files, zone, within_m)
    ch, lo, hi = (np.array([tr[k] for tr in found], float) for k in ("channel", "lo", "hi"))
    first, last = (np.array([tr[k] for tr in found], float) for k in ("first", "last"))
    mid = np.array([np.median([e["pos"] for e in tr["events"]]) for tr in found])

    def near(a: Alarm):
        """The tracks at the alarm's place, how far each is from it, and how far the alarm's time is from each span."""
        apart = np.maximum(np.maximum(lo - a.pos_m, a.pos_m - hi), 0.0)
        at = np.flatnonzero((apart <= within_m) & ((ch == a.channel) | (ch == 0) | (a.channel == 0) | any_channel))
        return at, apart[at], a.t - np.clip(a.t, first[at], last[at])

    measured = None
    if clock_offset is None:
        gaps = np.sort(np.concatenate([near(a)[2] for a in alarms])) if len(found) else np.zeros(0)
        agree = np.searchsorted(gaps, gaps + WINDOW_S, "right") - np.arange(len(gaps))
        clock_offset = 0.0
        if len(gaps) and agree.max() >= 3:                    # the difference most pairs share; of equals, the smallest
            best = min(np.flatnonzero(agree == agree.max()), key=lambda i: abs(gaps[i]))
            clock_offset = float(np.median(gaps[best:best + agree[best]]))
            measured = int(agree[best])
    began, ended = span(files, zone)
    rows, taken, after = [], {}, []
    for n, a in enumerate(alarms):
        at, apart, gap = near(a)
        off = np.abs(gap - clock_offset)
        inside = began <= a.t - clock_offset <= ended
        row = {"alarm_id": a.id, "alarm_time": stamp(a.t), "channel": a.channel, "pos_m": f"{a.pos_m:.1f}",
               "type": a.type, "verdict": a.verdict, "activity": a.activity, "paired": "", **dict.fromkeys(FEED, "")}
        if inside and len(at) and off.min() <= within_s:
            i = min(range(len(at)), key=lambda i: (off[i], apart[i], abs(a.t - first[at[i]])))
            tr = found[at[i]]
            kinds = Counter(str(find(e["doc"], WHAT) or "") for e in tr["events"])
            sure = [v for v in (find(e["doc"], SURE) for e in tr["events"]) if _number(v)]
            row.update(paired="yes", track=tr["id"], feed_channel=tr["channel"], feed_first=stamp(tr["first"]), feed_last=stamp(tr["last"]),
                       feed_pos_m=f"{mid[at[i]]:.1f}", feed_messages=len(tr["events"]),
                       feed_kinds="; ".join(f"{k} x{c}" for k, c in kinds.most_common() if k),
                       feed_confidence_max=f"{max(sure):g}" if sure else "",
                       seconds_after_feed_first=f"{a.t - tr['first']:.1f}", seconds_after_feed_last=f"{a.t - tr['last']:.1f}",
                       metres_apart=f"{a.pos_m - mid[at[i]]:.0f}")
            taken.setdefault(at[i], []).append(a.id or str(n + 1))
            after.append(a.t - tr["first"])
            a_first, a_last, a_ch = min(tr["first"], a.t - clock_offset), max(tr["last"], a.t - clock_offset), tr["channel"]
        else:
            row["paired"] = "no feed event at its place and time" if inside else "outside the feed log's time"
            a_first = a_last = a.t - clock_offset
            a_ch = 0 if any_channel else a.channel
        row["_clip"] = {"n": n, "name": f"{n + 1:05d}" + re.sub(r"[^A-Za-z0-9_-]", "_", f"_{a.id}"[:40] if a.id else ""),
                        "channel": a_ch if any_channel else a.channel or a_ch, "from": a_first - 60, "to": min(a_last, a_first + 900) + 30,
                        "pos": a.pos_m, "t": a.t - clock_offset}
        rows.append(row)
    cut = _clips(files, zone, [r["_clip"] for r in rows], within_m, out / "signal", stamp, say) if signal else {}
    for r in rows:
        c = cut.get(r.pop("_clip")["n"])
        if signal:
            r.update(signal_lines=c["lines"] if c else 0, signal_peak=f"{c['peak']:g}" if c else "",
                     signal_peak_time=stamp(c["peak_t"]) if c else "",
                     signal_peak_metres_apart=f"{c['peak_pos'] - float(r['pos_m']):.0f}" if c else "",
                     signal_file=c["file"] if c else "")
    _table(out / "pairs.csv", rows)
    covered = lambda tr: alarms[0].t <= tr["first"] + clock_offset <= alarms[-1].t
    alone = [{"track": tr["id"], "export_covers_its_time": "yes" if covered(tr) else "no", "feed_first": stamp(tr["first"]),
              "feed_last": stamp(tr["last"]), "channel": tr["channel"], "pos_m": f"{mid[i]:.1f}",
              "messages": len(tr["events"]),
              "kinds": "; ".join(f"{k} x{c}" for k, c in Counter(str(find(e["doc"], WHAT) or "") for e in tr["events"]).most_common() if k)}
             for i, tr in enumerate(found) if i not in taken]
    _table(out / "feed_only.csv", alone)
    _table(out / "feed_events.csv", [{"track": tr["id"], "alarm_ids": "; ".join(taken.get(i, [])), "feed_time": stamp(e["t"]),
                                      **flat(e["doc"])} for i, tr in enumerate(found) for e in tr["events"]])
    paired = sum(r["paired"] == "yes" for r in rows)
    outside = sum(r["paired"].startswith("outside") for r in rows)
    summary = {"alarms": len(alarms), "outside_feed_log": outside, "paired": paired, "no_feed_event": len(alarms) - outside - paired,
               "feed_tracks": len(found), "feed_event_messages": sum(len(tr["events"]) for tr in found),
               "feed_only": len(alone), "feed_only_while_export_covers": sum(r["export_covers_its_time"] == "yes" for r in alone),
               "clock_offset_s": round(clock_offset, 1), "clock_offset_from_pairs": measured,
               "feed_log_from": stamp(began), "feed_log_to": stamp(ended), "feed_zone_hours": zone / 3600, "times_shown_in_utc_plus_hours": zone_hours, "within_m": within_m, "within_s": within_s}
    if after:
        summary.update(alarm_after_feed_first_s={k: round(float(np.percentile(after, q)), 1)
                                                 for k, q in (("median", 50), ("tenth", 10), ("ninetieth", 90))},
                       metres_apart_median=round(float(np.median([abs(float(r["metres_apart"])) for r in rows if r["paired"] == "yes"])), 0))
    if signal:
        summary["alarms_with_signal"] = len(cut)
    (out / "pair.json").write_text(json.dumps(summary, indent=1))
    return summary


def _table(path: Path, rows: list[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        w.writeheader()
        w.writerows(rows)


def _clips(files: list[Path], zone: float, clips: list[dict], within_m: float, out: Path, stamp, say) -> dict:
    """One pass over the signal messages: each clip's lines, `within_m` either side of its place, go to a table
    of its own (time, channel, display, then a column per bin, named by its distance). Returns what each held."""
    shutil.rmtree(out, ignore_errors=True)
    by_minute, held, handles, read = {}, {}, {}, 0
    for c in clips:
        for minute in range(int(c["from"] // 60), int(c["to"] // 60) + 1):
            by_minute.setdefault(minute, []).append(c)
    try:
        for path in files:
            for doc in _read(path):
                values = _signal(doc)
                if values is None:
                    break                                     # a file of another kind
                read += 1
                if read % 20000 == 0:
                    say(f"{read} signal messages read")
                t, bin_m, start_m = when(doc, zone), find(doc, BIN_M), find(doc, START_M)
                if t is None or not _number(bin_m) or not bin_m:
                    continue
                start_m = start_m if _number(start_m) else 0.0
                channel = find(doc, CHANNEL)
                channel = int(channel) if _number(channel) else 0
                for c in by_minute.get(int(t // 60), ()):
                    if not (c["from"] <= t <= c["to"]) or (c["channel"] and channel and c["channel"] != channel):
                        continue
                    i0 = max(0, int((c["pos"] - within_m - start_m) / bin_m))
                    part = values[i0:max(i0, int((c["pos"] + within_m - start_m) / bin_m) + 1)]
                    if not part or not all(_number(v) for v in part):
                        continue
                    h = held.setdefault(c["n"], {"file": f"signal/{c['name']}.csv", "lines": 0, "peak": float("-inf")})
                    if h["file"] not in handles:
                        if len(handles) >= 50:                # clips come and go in time order: few are open at once
                            for f in handles.values():
                                f.close()
                            handles.clear()
                        out.mkdir(parents=True, exist_ok=True)
                        handles[h["file"]] = open(out.parent / h["file"], "a", newline="", encoding="utf-8")
                        if not h["lines"]:
                            csv.writer(handles[h["file"]]).writerow(
                                ["time", "time_unix", "channel", "display"] + [f"{start_m + (i0 + i) * bin_m:g} m" for i in range(len(part))])
                    csv.writer(handles[h["file"]]).writerow([stamp(t), f"{t:.3f}", channel, find(doc, DISPLAY) or ""] + part)
                    h["lines"] += 1
                    top = max(range(len(part)), key=part.__getitem__)
                    if part[top] > h["peak"]:
                        h.update(peak=part[top], peak_t=t, peak_pos=start_m + (i0 + top) * bin_m)
    finally:
        for f in handles.values():
            f.close()
    return held


def lines(s: dict, out) -> list[str]:
    """The summary in words."""
    inside = s["alarms"] - s["outside_feed_log"]
    text = [f"The feed log runs from {s['feed_log_from']} to {s['feed_log_to']} (UTC{s['times_shown_in_utc_plus_hours']:+g} h, as every time here)",
            f"{s['alarms']} alarms in the export, {inside} within the feed log's time: {s['paired']} paired with a feed "
            f"event, {s['no_feed_event']} with none at their place and time",
            f"{s['feed_tracks']} things the feed followed ({s['feed_event_messages']} event messages): {s['feed_only']} "
            f"have no alarm in the export, {s['feed_only_while_export_covers']} of them while the export was running "
            "(an event is not always an alarm)"]
    if s["clock_offset_from_pairs"]:
        text.append(f"The export's alarm times are {abs(s['clock_offset_s']):g} s {'later' if s['clock_offset_s'] >= 0 else 'earlier'} "
                    f"than the feed's events at the same place ({s['clock_offset_from_pairs']} pairings agree), and the "
                    "pairing allows for it; --clock-offset sets it yourself")
    if s["paired"] < 0.5 * inside or not inside:
        text.append("Few alarms paired. Check that the two cover the same hours (--zone), that the list's place is the "
                    "feed's (--columns, --unit; compare pos_m in pairs.csv with feed_only.csv), and that both number the "
                    "fibres alike (--any-channel pairs by place and time alone); --within-m and --within-s widen the search")
    if "alarm_after_feed_first_s" in s:
        a = s["alarm_after_feed_first_s"]
        text.append(f"An alarm's time is a median {a['median']:g} s after the feed first shows it (most between {a['tenth']:g} "
                    f"and {a['ninetieth']:g} s), a median {s['metres_apart_median']:g} m from it")
    if "alarms_with_signal" in s:
        text.append(f"{s['alarms_with_signal']} alarms have their signal in {Path(out) / 'signal'}")
    text.append(f"One row per alarm in {Path(out) / 'pairs.csv'}; the feed's events with no alarm in "
                f"{Path(out) / 'feed_only.csv'}; every event message in {Path(out) / 'feed_events.csv'}")
    return text
