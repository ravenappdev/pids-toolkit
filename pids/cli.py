"""pids: the command line. Four commands do the work; each has --help.

    record     record the stream exactly as it arrives, until Ctrl-C
    dump       write a recording out as JSON, every message whole, one file per kind
    alarms     read an alarm list (CSV or Excel) and say what each column was taken to be
    pair       pair the alarm list with the dumped feed by place and time: each alarm's
               feed event and signal, and what the feed showed that the list does not

    doctor     what this desktop is, and whether the bundle is intact
    selftest   prove the install end to end on made-up data

And for when something needs a closer look, or for what comes next:

    inspect    a recording's frames raw            har       trace a page's data in a DevTools export
    probe      work out a recording's format       decode    turn a recording into a waterfall
    picture    draw part of a waterfall            match     cut each alarm's signal for a model
    train      train and test a first model        live      judge alarms as they arrive
    simulate   a stand-in controller, away from the plant
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__, guard


def _source(p) -> None:
    p.add_argument("source", help="ws://host:port/path (or wss://), http://, https://, tcp://host:port, udp://:port")
    p.add_argument("--seconds", type=float, help="stop after this long (default: run until Ctrl-C)")
    p.add_argument("--send", action="append", default=[], metavar="FILE|TEXT",
                   help="a message to send once connected, or the sent.json that 'har' wrote; repeatable")
    p.add_argument("--header", action="append", default=[], metavar="NAME:VALUE", help="an extra request header")
    p.add_argument("--every", type=float, default=1.0, help="seconds between fetches (http)")
    p.add_argument("--insecure", action="store_true", help="accept a certificate no authority signed (wss, https)")


def _json(text: str):
    """JSON given inline or as a file."""
    return json.loads(Path(text).read_text() if Path(text).is_file() else text)


def _alarm_how(a) -> dict:
    return {"zone_hours": a.zone, "unit": a.unit, "month_first": a.month_first,
            "columns": _json(a.columns) if a.columns else None}


def _how(a) -> dict:
    send = []
    for item in a.send:
        send += json.loads(Path(item).read_text()) if Path(item).is_file() else [item]
    return {"send": send, "headers": [tuple(s.strip() for s in h.split(":", 1)) for h in a.header],
            "every": a.every, "insecure": a.insecure}


def _doctor(a):
    from .doctor import doctor
    lines = doctor(a.reach)
    print("\n".join(lines))
    if a.out:
        Path(a.out).mkdir(parents=True, exist_ok=True)
        (Path(a.out) / "machine.txt").write_text("\n".join(lines) + "\n")


def _alarms(a):
    from . import alarms
    found, info = alarms.load(a.file, **_alarm_how(a))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    lines = alarms.summary(found, info)
    alarms.save(found, out / "alarms.csv")
    (out / "alarm_summary.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines), f"\nWritten to {out}")


def _har(a):
    from .har import import_har
    rows, streams = import_har(a.file, a.out)
    print(f"{len(rows)} requests; the largest:")
    for r in rows[:8]:
        print(f"  {r['bytes']:>10} bytes  {r['kind'] or r['type']:<12} {r['address']}")
    for s in streams:
        print(f"WebSocket traffic saved as a recording in {s} (its subscribe messages in sent.json)")
    if not streams:
        print("No WebSocket frames in the export. Reload the page with DevTools open before exporting, "
              "or the page may poll: look at the largest addresses above.")


def _record(a):
    from .record import record
    totals = record(a.source, a.out, seconds=a.seconds, keep_gb=a.keep_gb, **_how(a))
    print(f"Recorded {totals['frames']} frames, {totals['bytes'] / 1e6:.1f} MB in {totals['seconds']} s to {a.out}: "
          f"{totals['gb_per_day']} GB a day at this rate, {totals['reconnects']} reconnects")


def _inspect(a):
    from .recording import Recording, inspect
    print("\n".join(inspect(Recording(a.recording), a.frames)))


def _dump(a):
    from .messages import dump
    from .recording import Recording
    counts = dump(Recording(a.recording), a.out, a.minutes)
    print("\n".join(f"{n:8d}  {kind}.jsonl" for kind, n in sorted(counts.items(), key=lambda kv: -kv[1])))
    print(f"Written to {a.out}; every key of every kind is listed in {Path(a.out) / 'fields.txt'}")


def _probe(a):
    from . import probe, waterfall
    from .recording import Recording
    rec = Recording(a.recording)
    try:
        layout, description = probe.probe(rec)
    except ValueError as e:
        raise ValueError(f"{e}. See what the recording holds with: pids inspect {a.recording}") from None
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    layout.save(out / "layout.json")
    (out / "format_description.txt").write_text("\n".join(description) + "\n")
    print("\n".join(description))
    wf = waterfall.decode(_first(rec, 2000), layout, out / "guess")
    for ch in wf.channels:
        waterfall.picture(wf, out / f"guess_channel{ch}.png", ch)
    print(f"\nLayout in {out / 'layout.json'}; check guess_channel*.png in {out} against the real waterfall.")


def _first(rec, limit):
    """The recording's first frames only, for a quick look."""
    from types import SimpleNamespace
    return SimpleNamespace(frames=lambda *kinds: rec.frames(*kinds, limit=limit), meta=rec.meta)


def _decode(a):
    from . import waterfall
    from .layout import Layout
    from .recording import Recording
    layout = Layout.load(a.layout)
    layout.channel = a.channel or layout.channel
    wf = waterfall.decode(Recording(a.recording), layout, a.out)
    if a.bin_m:
        wf.calibrate(a.bin_m, a.start_m)
    for ch in wf.channels:
        first, last = wf.span(ch)
        print(f"channel {ch}: {(last - first) / 60:.1f} minutes, {wf.info(ch)['bins']} bins, "
              f"{wf.info(ch)['rate']:.2f} lines a second")
    print(f"Waterfall in {a.out}")


def _picture(a):
    from .waterfall import Waterfall, picture
    wf = Waterfall(a.waterfall)
    ch = a.channel or wf.channels[0]
    first = wf.span(ch)[0]
    t0, t1 = (first + 60 * m for m in a.minutes) if a.minutes else (None, None)
    print("Drawn:", picture(wf, a.out, ch, t0, t1, a.km))


def _match(a):
    from . import alarms
    from .layout import Layout
    from .match import match, read
    from .recording import Recording
    from .waterfall import Waterfall, picture
    found, _ = alarms.load(a.alarms, **_alarm_how(a))
    out = Path(a.out)
    if (Path(a.source) / "recording.json").exists():          # a recording: work out its format and decode it here
        wf = read(Recording(a.source), out, Layout.load(a.layout) if a.layout else None)
        for ch in wf.channels:
            said = wf.said(ch)
            print(f"channel {ch}: {(wf.span(ch)[1] - wf.span(ch)[0]) / 60:.1f} minutes, {wf.info(ch)['bins']} bins"
                  + (f", {said[0]:g} m a bin from {said[1]:g} m as the frames say" if said else ", no scale in the frames"))
    else:
        wf = Waterfall(a.source)
    if a.fit:
        wf.forget()
    if a.bin_m:
        wf.calibrate(a.bin_m, a.start_m)
    s = match(wf, found, a.out, a.before, a.after, a.half_m, a.clock_offset)
    for ch in wf.channels:
        picture(wf, Path(a.out) / f"alarms_channel{ch}.png", ch,
                marks=[(x.t - a.clock_offset, x.pos_m, x.verdict[:1].upper() or "?") for x in found if x.channel == ch])
    print(json.dumps(s, indent=1))
    if s.get("lead_s_shortest", 1) < 0:
        print("Some alarms come BEFORE their signal: the two clocks differ. Try --clock-offset.")
    print(f"One row per alarm in {out / 'matches.csv'}")


def _pair(a):
    from . import alarms
    from .pair import lines, pair
    found, _ = alarms.load(a.alarms, **_alarm_how(a))
    s = pair(found, a.feed, a.out, a.within_m, a.within_s, a.clock_offset, a.zone, not a.no_signal, a.any_channel)
    print("\n".join(lines(s, a.out)))


def _train(a):
    from .model import train
    print("\n".join(train(a.matches, a.out)[1]), f"\nModel in {Path(a.out) / 'model.joblib'}")


def _live(a):
    from .layout import Layout
    from .live import live
    from .model import load
    given = live(a.source, Layout.load(a.layout), load(a.model), a.out, seconds=a.seconds, alarms_file=a.alarms_file,
                 alarm_how=_alarm_how(a), **_how(a))
    print(f"{len(given)} alarms judged; verdicts in {Path(a.out) / 'verdicts.csv'}")


def _simulate(a):
    from .simulator import simulate
    simulate(a.host, a.port, a.format, a.speed, a.tcp, a.udp, seed=a.seed, bins=a.bins, every=a.event_every,
             station_m=None if a.station_km is None else a.station_km * 1000)


def _selftest(a):
    from .selftest import selftest
    return 0 if selftest(a.out, a.quick) else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="pids", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", metavar="command", required=True)

    def command(name, run, help, out=None):
        p = sub.add_parser(name, help=help, description=help)
        p.set_defaults(run=run)
        if out is not None:
            p.add_argument("--out", default=out, help=f"where to write (default: {out})")
        return p

    def alarm_options(p):
        p.add_argument("--zone", type=float, default=5.5, help="the list's time zone, hours ahead of UTC (default 5.5)")
        p.add_argument("--unit", choices=("auto", "km", "m"), default="auto", help="the unit of the distance column")
        p.add_argument("--month-first", action="store_true", help="dates are month/day, not day/month")
        p.add_argument("--columns", metavar="JSON", help='which column is which, when the guess is wrong: '
                       'inline or a file, e.g. {"position": "Dist", "verdict": "Status"}')

    def scale_options(p):
        p.add_argument("--bin-m", type=float, help="metres per distance bin, every channel, if known "
                       "(negative for a fibre laid against the chainage); else match fits each channel")
        p.add_argument("--start-m", type=float, default=0.0, help="chainage of the first bin, metres")

    p = command("doctor", _doctor, "Report what this desktop is: processor, memory, disk, Excel, PostgreSQL, bundle integrity.")
    p.add_argument("--reach", action="append", default=[], metavar="HOST:PORT", help="also test a plant address")
    p.add_argument("--out", help="also save the report in this folder")

    p = command("alarms", _alarms, "Read an alarm list (CSV or Excel) and profile it.", "out/alarms")
    p.add_argument("file")
    alarm_options(p)

    p = command("har", _har, "Trace the waterfall page's data in a DevTools export (HAR).", "out/har")
    p.add_argument("file")

    p = command("record", _record, "Record a source exactly as it arrives.", "out/recording")
    _source(p)
    p.add_argument("--keep-gb", type=float, help="keep only the newest part of the recording, up to this size")

    p = command("inspect", _inspect, "Show a recording's frames raw: kinds, sizes and the first few in hex or text.")
    p.add_argument("recording")
    p.add_argument("--frames", type=int, default=12, help="how many frames to show (default 12)")

    p = command("dump", _dump, "Write a recording as JSON: every message whole, one file per kind, one message a line.",
                "out/dump")
    p.add_argument("recording")
    p.add_argument("--minutes", type=float, nargs=2, metavar=("FROM", "TO"), help="only this part, minutes from the start")

    p = command("probe", _probe, "Work out a recording's frame format; writes layout.json and a description.", "out/probe")
    p.add_argument("recording")

    p = command("decode", _decode, "Turn a recording into a waterfall, using a layout.", "out/waterfall")
    p.add_argument("recording")
    p.add_argument("--layout", required=True, help="the layout.json that 'probe' wrote")
    p.add_argument("--channel", type=int, help="the channel, when the frames do not say (default 1)")
    scale_options(p)

    p = command("picture", _picture, "Draw part of a waterfall.", "out/waterfall.png")
    p.add_argument("waterfall")
    p.add_argument("--channel", type=int)
    p.add_argument("--minutes", type=float, nargs=2, metavar=("FROM", "TO"), help="minutes from the start")
    p.add_argument("--km", type=float, nargs=2, metavar=("FROM", "TO"))

    p = command("pair", _pair, "Pair the alarm list with the feed's own log, by place and time.", "out/pair")
    p.add_argument("feed", help="the folder 'dump' wrote, or one .jsonl file of the feed's messages")
    p.add_argument("alarms")
    p.add_argument("--within-m", type=float, default=250.0, help="how far an alarm may lie from its feed event (default 250)")
    p.add_argument("--within-s", type=float, default=300.0, help="how far in time, once the clocks agree (default 300)")
    p.add_argument("--clock-offset", type=float, help="seconds the alarm list's clock reads ahead of the feed's "
                   "(default: measured from the pairs)")
    p.add_argument("--any-channel", action="store_true", help="pair by place and time alone, when the list numbers "
                   "the fibres differently from the feed")
    p.add_argument("--no-signal", action="store_true", help="do not cut each alarm's signal out of the feed")
    alarm_options(p)

    p = command("match", _match, "Cut every alarm's signal from a recording, for a model.", "out/match")
    p.add_argument("source", help="a recording (its format is worked out here), or a waterfall that 'decode' wrote")
    p.add_argument("alarms")
    p.add_argument("--layout", help="a layout.json corrected by hand, instead of working the format out")
    p.add_argument("--fit", action="store_true", help="fit each channel's distances from the alarms, "
                   "ignoring what the frames say: for an alarm list in chainage and frames in fibre distance")
    p.add_argument("--before", type=float, default=60.0, help="seconds of signal before each alarm (default 60)")
    p.add_argument("--after", type=float, default=0.0, help="seconds after (default 0: a verdict cannot wait)")
    p.add_argument("--half-m", type=float, default=250.0, help="metres either side of the alarm (default 250)")
    p.add_argument("--clock-offset", type=float, default=0.0, help="seconds the alarm list's clock runs ahead")
    alarm_options(p)
    scale_options(p)

    p = command("train", _train, "Train and test the first model from a match folder.", "out/model")
    p.add_argument("matches")

    p = command("live", _live, "Judge alarms as they arrive, from the live stream.", "out/live")
    _source(p)
    p.add_argument("--layout", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--alarms-file", help="an alarm export to watch, if alarms do not come on the stream")
    alarm_options(p)

    p = command("simulate", _simulate, "Run a stand-in controller with made-up signal and alarms.")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--format", default="wfl1", choices=("wfl1", "f32be", "i16zlib", "json", "jsonb64", "typed"))
    p.add_argument("--speed", type=float, default=1.0, help="run the clock this many times faster")
    p.add_argument("--tcp", type=int, help="also offer the frames as a byte stream on this port")
    p.add_argument("--udp", metavar="HOST:PORT", help="also send the frames as datagrams to this address")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--bins", type=int, default=8000)
    p.add_argument("--event-every", type=float, default=15.0, help="mean seconds between events")
    p.add_argument("--station-km", type=float, help="the controller's chainage: channel 1 runs up the pipeline, "
                   "channel 2 down it (default: alarms give distance along the fibre)")

    p = command("selftest", _selftest, "Prove the install end to end on made-up data (about two minutes).", "out/selftest")
    p.add_argument("--quick", action="store_true")

    a = parser.parse_args(argv)
    try:
        return a.run(a) or 0
    except (guard.Refused, ValueError, FileNotFoundError) as e:
        print(f"pids: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
