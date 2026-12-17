"""Prove the install: walk the whole road on a made-up pipeline, on this machine alone.

A simulated controller runs on 127.0.0.1 with its clock sped up, so half an hour of trains,
vehicles and digging passes in a minute. It sits mid-pipeline as a station does, its two
fibres running opposite ways from a chainage far from zero. Every step a visit needs is
then run against it, and checked against what the simulator knows to be true. Nothing
leaves this computer.
"""

from __future__ import annotations

import base64
import json
import shutil
import socket
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from . import alarms, guard, har, live, match, messages, model, probe, record, say, waterfall
from .doctor import doctor
from .layout import Layout
from .recording import BINARY, SENT, TEXT, Recording, Writer
from .simulator import FORMATS, WFL1, Controller, Scenario

SUBSCRIBE = [json.dumps({"action": "subscribe", "stream": "waterfall", "channels": [1, 2]}),
             json.dumps({"action": "subscribe", "stream": "alarms"})]
BINS, SPEED, STATION_M = 4000, 30.0, 120_000.0


def _expect(layout: Layout, fmt: str) -> str:
    """Fail unless the probe found what the simulator's format really is."""
    _, steps, offset, dtype = FORMATS[fmt]
    got = (layout.unwrap, (layout.values or {}).get("offset"), (layout.values or {}).get("dtype"))
    if got != (steps, offset, dtype):
        raise AssertionError(f"{fmt}: probe found {got}, the truth is {(steps, offset, dtype)}")
    roles = {f["role"] for f in layout.fields}
    if "channel" not in roles or "time" not in roles:
        raise AssertionError(f"{fmt}: channel or time field not found (found {sorted(roles)})")
    return f"{fmt}: {dtype or 'JSON list'} at byte {offset}" if dtype else f"{fmt}: a JSON list"


def _record(c):
    c.stats = record.record(c.ws, c.out / "recording", seconds=c.seconds, send=SUBSCRIBE, say=lambda s: None)
    assert c.stats["frames"] > 100 and c.stats["reconnects"] == 0, c.stats
    return f"{c.stats['frames']} frames, {c.stats['bytes'] / 1e6:.0f} MB, no reconnects"


def _probe(c):
    c.layout, c.description = probe.probe(Recording(c.out / "recording"))
    c.layout.save(c.out / "layout.json")
    (c.out / "format_description.txt").write_text("\n".join(c.description) + "\n")
    return _expect(c.layout, "wfl1")


def _decode(c):
    c.wf = waterfall.decode(Recording(c.out / "recording"), c.layout, c.out / "waterfall")
    truth = Layout(values={"offset": WFL1.size, "dtype": "<u2", "count": BINS},
                   fields=[{"role": "channel", "offset": 6, "dtype": "<u2"}, {"role": "time", "offset": 12, "dtype": "<f8"}])
    ours = [l for l in c.layout.lines(Recording(c.out / "recording").frames(limit=400))]
    theirs = [l for l in truth.lines(Recording(c.out / "recording").frames(limit=400))]
    assert len(ours) == len(theirs) > 0 and all(
        a.channel == b.channel and a.t == b.t and np.array_equal(a.values, b.values) for a, b in zip(ours, theirs))
    lines = sum(ch["lines"] for info in c.wf.meta["channels"].values() for ch in info["chunks"])
    waterfall.picture(c.wf, c.out / "waterfall.png")
    return f"{lines} lines on channels {c.wf.channels}, identical to the true decode"


def _alarms(c):
    conn = __import__("http.client").client.HTTPConnection("127.0.0.1")
    conn.sock = guard.connect("127.0.0.1", c.ctl.port)
    conn.request("GET", "/export/alarms.csv")
    (c.out / "alarm_export.csv").write_bytes(conn.getresponse().read())
    c.alarms, info = alarms.load(c.out / "alarm_export.csv")
    (c.out / "alarm_summary.txt").write_text("\n".join(alarms.summary(c.alarms, info)) + "\n")
    sc, truth = c.ctl.sc, c.ctl.sc.alarms[0]
    assert abs(c.alarms[0].pos_m - sc.chainage(truth["channel"], truth["pos"])) < 1
    assert abs(c.alarms[0].t - (sc.t0 + truth["t"] + 7)) < 1
    return f"{len(c.alarms)} alarms, header found on row {info['header_row']}, distances in {info['position_unit']}"


def _match(c):
    sc = c.ctl.sc
    c.match = match.match(c.wf, c.alarms, c.out / "match", clock_offset=sc.clock_offset)
    fits = []
    for ch, fit in c.match["fit"].items():
        truth = sc.chainage(int(ch), sc.bin_m) - sc.chainage(int(ch), 0.0)      # metres per bin, with its sign
        assert isinstance(fit, dict) and abs(fit["bin_m"] / truth - 1) < 0.01, (ch, fit)
        for b in (0, BINS):                                   # nowhere on the fibre is a clip pulled off its alarm
            off = fit["start_m"] + b * fit["bin_m"] - sc.chainage(int(ch), b * sc.bin_m)
            assert abs(off) < match.HALF_M / 4, (ch, fit, b, off)
        fits.append(f"channel {ch} {fit['bin_m']:+.3f} m a bin from km {fit['start_m'] / 1000:.3f}")
    assert c.match["inside_recording"] >= 20, c.match
    return (f"{c.match['inside_recording']} alarms matched; {', '.join(fits)} (truth ±{sc.bin_m} from km "
            f"{sc.station_m / 1000:.0f}); signal began a median {c.match['lead_s_median']} s before its alarm")


def _train(c):
    c.model, report = model.train(c.out / "match", c.out / "model")
    took = next(l for l in report if l.startswith("Time per verdict"))
    assert float(took.split("slowest ")[1].split(" ms")[0]) < 1000, took
    return next(l for l in report if "nuisance alarms removed" in l).strip() + "; " + took.lower()


def _live(c):
    verdicts = live.live(c.ws, c.layout, c.model, c.out / "live", seconds=12, send=SUBSCRIBE, say=lambda s: None)
    slowest = max(v["ms_to_verdict"] for v in verdicts)
    read = ["; kept" not in v["reason"] or v["verdict"] != "unsure" or bool(v["activity"]) for v in verdicts]
    assert verdicts and slowest < 1000, (len(verdicts), slowest)
    late = read[len(read) // 2:]                # the first arrive before enough signal is held, and are rightly kept
    assert sum(late) >= 0.9 * len(late), [v["reason"] for v in verdicts]        # then each is judged from its own signal
    return f"{len(verdicts)} alarms judged as they arrived, {sum(read)} from their signal, slowest {slowest:.0f} ms"


def _formats(c):
    """Formats the probe was not written around, made here without the network."""
    found = []
    for fmt in ("f32be", "i16zlib", "json", "jsonb64", "typed"):
        sc = Scenario(seed=3, bins=1500, hours=0.05)
        with Writer(c.out / "formats" / fmt, "ws://simulated") as w:
            for n in range(1, 151):
                for ch in (1, 2):
                    frame = FORMATS[fmt][0](ch, n, sc.t0 + n / sc.rate, sc.line(ch, n / sc.rate), sc.bin_m)
                    w.write(TEXT if isinstance(frame, str) else BINARY,
                            frame.encode() if isinstance(frame, str) else frame, sc.t0 + n / sc.rate)
                if n % 20 == 0:
                    w.write(TEXT, json.dumps({"type": "health", "ok": True}).encode(), sc.t0 + n / sc.rate)
        found.append(_expect(probe.probe(Recording(c.out / "formats" / fmt))[0], fmt))
    return "; ".join(found)


def _tcp(c):
    record.record(f"tcp://127.0.0.1:{c.ctl.tcp_port}", c.out / "tcp", seconds=4, say=lambda s: None)
    layout, _ = probe.probe(Recording(c.out / "tcp"))
    assert layout.stream and layout.stream["frame_bytes"] == WFL1.size + 2 * BINS, layout.stream
    return _expect(layout, "wfl1") + f", cut from a byte stream into {layout.stream['frame_bytes']}-byte frames"


def _udp(c):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    sender = Controller(Scenario(seed=5, bins=BINS, hours=0.1), "wfl1", SPEED).start(
        host="127.0.0.1", port=0, udp=("127.0.0.1", port))
    try:
        stats = record.record(f"udp://127.0.0.1:{port}", c.out / "udp", seconds=4, say=lambda s: None)
    finally:
        sender.stop()
    return f"{stats['frames']} datagrams; " + _expect(probe.probe(Recording(c.out / "udp"))[0], "wfl1")


def _http(c):
    stats = record.record(f"http://127.0.0.1:{c.ctl.port}/latest", c.out / "http", seconds=4, every=0.1, say=lambda s: None)
    layout, _ = probe.probe(Recording(c.out / "http"))
    assert layout.values == c.layout.values, layout.values
    return f"{stats['frames']} polls, same layout found"


def _har(c):
    """A DevTools export in Chrome's shape, built from the recording, must come back unchanged."""
    frames = list(Recording(c.out / "recording").frames(limit=300))
    messages = [{"type": "send" if f.kind == SENT else "receive", "time": f.t, "opcode": 2 if f.kind == BINARY else 1,
                 "data": base64.b64encode(f.data).decode() if f.kind == BINARY else f.data.decode()} for f in frames]
    entry = lambda url, **more: {"request": {"method": "GET", "url": url, "headers": [{"name": "Cookie", "value": "secret"}]},
                                 "response": {"status": 200, "content": {"size": 989, "mimeType": "text/html"}}, **more}
    export = {"log": {"entries": [entry("http://10.0.0.5/?token=secret"),
                                  entry("ws://10.0.0.5/ws", _resourceType="websocket", _webSocketMessages=messages)]}}
    (c.out / "page.har").write_text(json.dumps(export))
    rows, streams = har.import_har(c.out / "page.har", c.out / "har")
    back = list(Recording(streams[0]).frames())
    assert [(f.kind, f.data) for f in back] == [(f.kind, f.data) for f in frames]
    assert json.loads((streams[0] / "sent.json").read_text()) == SUBSCRIBE
    assert "secret" not in (c.out / "har" / "requests.csv").read_text()
    return f"the page's data traced to {rows[0]['address']}; {len(back)} frames and the subscribe messages recovered"


def _messages(c):
    """A controller that speaks JSON messages by kind, as real ones do: dump them whole, then match with nothing given."""
    sc = Scenario(seed=5, bins=1500, every=5.0, hours=0.3)
    ctl = Controller(sc, "typed", SPEED).start(host="127.0.0.1", port=0)
    try:
        record.record(f"ws://127.0.0.1:{ctl.port}/ws", c.out / "typed", seconds=10, send=SUBSCRIBE, say=lambda s: None)
        (c.out / "typed_alarms.csv").write_text(sc.alarms_csv(ctl.now()), encoding="utf-8")
    finally:
        ctl.stop()
    rec = Recording(c.out / "typed")
    counts = messages.dump(rec, c.out / "typed_dump")
    assert counts.get("fibreshot", 0) > 100 and counts.get("event", 0) > 5 and counts.get("status", 0) > 0, counts
    with open(c.out / "typed_dump" / "fibreshot.jsonl", encoding="utf-8") as f:
        first = json.loads(f.readline())
    assert len(first["amplitudes"]) == first["numAmplitudes"] == sc.bins, first["numAmplitudes"]
    wf, events = match.read(rec, c.out / "typed_match")
    assert all(wf.said(ch) == (sc.bin_m, 0.0) for ch in wf.channels), [wf.said(ch) for ch in wf.channels]
    listed, _ = alarms.load(c.out / "typed_alarms.csv")
    s = match.match(wf, listed, c.out / "typed_match", clock_offset=sc.clock_offset, events=events)
    assert not s["fit"] and s["inside_recording"] >= 10 and s["with_events"] >= 0.9 * s["inside_recording"], s
    assert s["with_signal"] >= 0.8 * s["inside_recording"], s
    return (f"{sum(counts.values())} messages of {len(counts)} kinds written whole; {s['inside_recording']} alarms matched "
            f"at the frames' own {sc.bin_m} m a bin, {s['with_events']} with the controller's events beside them")


def _guard(c):
    for address in ("8.8.8.8", "1.1.1.1"):
        try:
            guard.plant_ip(address)
        except guard.Refused:
            continue
        raise AssertionError(f"{address} was not refused")
    return "public addresses are refused; " + guard.plant_ip("127.0.0.1") + " and plant ranges are allowed"


def _doctor(c):
    lines = doctor()
    (c.out / "machine.txt").write_text("\n".join(lines) + "\n")
    return "; ".join(l.split(None, 1)[0] + " " + l.split(None, 1)[1].strip() for l in lines[:4])


STEPS = (("record a WebSocket stream", _record), ("work out its format", _probe), ("decode to a waterfall", _decode),
         ("read the alarm export", _alarms), ("fit distances and match alarms", _match),
         ("train a first model", _train), ("judge alarms live", _live), ("other frame formats", _formats),
         ("a plain byte stream (TCP)", _tcp), ("datagrams (UDP)", _udp), ("a page that polls (HTTP)", _http),
         ("a browser DevTools export", _har), ("JSON messages by kind", _messages),
         ("plant addresses only", _guard), ("this machine", _doctor))


def selftest(out, quick: bool = False, say=say) -> bool:
    out = Path(out)
    if out.exists() and any(out.iterdir()):                   # a recording carries on where it stopped: start clean
        if not (out / "selftest_report.txt").exists():
            raise ValueError(f"{out} holds something other than an earlier self-test; give another folder with --out")
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)
    ctl = Controller(Scenario(seed=11, bins=BINS, every=8.0, hours=1.0, station_m=STATION_M), "wfl1", SPEED).start(
        host="127.0.0.1", port=0, tcp_port=0)
    c = SimpleNamespace(out=out, ctl=ctl, ws=f"ws://127.0.0.1:{ctl.port}/ws", seconds=30 if quick else 50)
    results = []
    try:
        for name, step in STEPS:
            started = time.time()
            try:
                status, detail = "PASS", step(c)
            except Exception as e:
                status, detail = "FAIL", f"{type(e).__name__}: {e}"
                (out / "selftest_errors.txt").open("a").write(f"--- {name}\n{traceback.format_exc()}\n")
            results.append(f"[{status}] {name} ({time.time() - started:.0f} s): {detail}")
            say(results[-1])
    finally:
        ctl.stop()
    failed = sum(r.startswith("[FAIL]") for r in results)
    results.append(f"RESULT: {len(results) - failed} of {len(results)} steps passed")
    say(results[-1])
    (out / "selftest_report.txt").write_text("\n".join(results) + "\n")
    return not failed
