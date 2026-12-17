"""The toolkit's tests. The self-test is the main one: it walks every step against the simulator."""

import base64
import csv
import datetime as dt
import gzip
import json
import ssl
import threading
from pathlib import Path

import numpy as np
import pytest

from pids import alarms, guard, match, messages, model, pair, probe, record, waterfall
from pids.layout import Layout
from pids.recording import BINARY, TEXT, Recording, Writer, inspect
from pids.selftest import selftest
from pids.simulator import FORMATS


def test_the_whole_road(tmp_path):
    assert selftest(tmp_path, quick=True), (tmp_path / "selftest_report.txt").read_text()


def test_a_recording_survives_a_crash_and_a_restart(tmp_path):
    with Writer(tmp_path, "ws://x", segment_mb=0.001) as w:
        for n in range(50):
            w.write(BINARY, bytes([n]) * 100, float(n))
    last = sorted(tmp_path.glob("seg-*.rec"))[-1]
    last.write_bytes(last.read_bytes()[:-30])                       # the power went mid-frame
    with Writer(tmp_path, "ws://x") as w:                           # and the recorder was started again
        w.write(BINARY, b"after", 99.0)
    frames = list(Recording(tmp_path).frames())
    assert [f.t for f in frames] == [float(n) for n in range(49)] + [99.0]


def test_a_recording_kept_to_a_size_drops_its_oldest_part(tmp_path):
    with Writer(tmp_path, "ws://x", segment_mb=0.01, keep_gb=0.00003) as w:
        for n in range(100):
            w.write(BINARY, bytes(1000), float(n))
    times = [f.t for f in Recording(tmp_path).frames()]
    assert times[-1] == 99.0 and times[0] > 0 and len(times) < 60


def test_alarm_lists_in_other_shapes(tmp_path):
    semicolons = tmp_path / "a.csv"
    semicolons.write_text("Event ID;Start Time;Distance (m);Channel;Result\n"
                          "7;2026-12-17T09:15:02Z;12500;2;Genuine intrusion\n"
                          "8;not a time;1;1;x\n")
    found, info = alarms.load(semicolons)
    assert info["skipped"] == 1 and info["position_unit"] == "m"
    assert (found[0].pos_m, found[0].channel, found[0].verdict) == (12500.0, 2, "genuine")
    assert found[0].t == dt.datetime(2026, 12, 17, 9, 15, 2, tzinfo=dt.timezone.utc).timestamp()

    import openpyxl
    book = openpyxl.Workbook()
    book.active.append(["Monthly alarm report"])
    book.active.append(["Alarm No", "Raised", "Chainage KM", "Fibre", "Field Verification"])
    book.active.append([1, dt.datetime(2026, 12, 17, 14, 45), 3.25, "Line 1", "Nuisance - tractor"])
    book.save(tmp_path / "a.xlsx")
    found, info = alarms.load(tmp_path / "a.xlsx")
    assert info["header_row"] == 2 and found[0].pos_m == 3250.0 and found[0].verdict == "nuisance"
    assert found[0].t == dt.datetime(2026, 12, 17, 9, 15, tzinfo=dt.timezone.utc).timestamp()   # 14:45 at +05:30

    twelve_hour = alarms.parse_time("17/12/2026 02:30:15 PM GMT+0530", dt.timezone.utc)
    assert twelve_hour == dt.datetime(2026, 12, 17, 9, 0, 15, tzinfo=dt.timezone.utc).timestamp()

    day_first = alarms.parse_time("03/04/2026 10:00:00 GMT+0530", dt.timezone.utc)                 # 3 April
    month_first = alarms.parse_time("03/04/2026 10:00:00 GMT+0530", dt.timezone.utc, month_first=True)   # 4 March
    assert day_first - month_first == 30 * 86400


@pytest.mark.parametrize("address", ["8.8.8.8", "1.1.1.1", "2001:4860:4860::8888"])
def test_public_addresses_are_refused(address):
    with pytest.raises(guard.Refused):
        guard.plant_ip(address)


@pytest.mark.parametrize("address", ["10.1.2.3", "172.16.0.9", "192.168.1.1", "127.0.0.1", "169.254.7.7"])
def test_plant_addresses_are_allowed(address):
    assert guard.plant_ip(address) == address


@pytest.mark.parametrize("written, unit, metres", [
    ("12+345", "km", 12345.0), ("KM 12 + 345", "m", 12345.0), ("1,017.250", "km", 1017250.0),
    ("12,345", "m", 12345.0), ("3.25", "km", 3250.0), ("12500", "m", 12500.0)])
def test_distances_as_exports_write_them(written, unit, metres):
    assert alarms.metres(written, unit) == metres


@pytest.mark.parametrize("written, verdict", [
    ("Non-Genuine", "nuisance"), ("Not genuine", "nuisance"), ("No threat", "nuisance"), ("not a threat", "nuisance"),
    ("Genuine, no damage", "genuine"), ("Genuine intrusion", "genuine"), ("False alarm", "false"), ("Pending", "")])
def test_a_negated_verdict_is_not_genuine(written, verdict):
    assert alarms.verdict_of(written) == verdict


def test_the_tidy_alarm_list_reads_back(tmp_path):
    saved = [alarms.Alarm("1", 1.8e9 + 0.25, 123456.7, 2, "Digging", "genuine", "Manual Digging")]
    alarms.save(saved, tmp_path / "alarms.csv")
    back, _ = alarms.load(tmp_path / "alarms.csv")
    assert (back[0].t, back[0].pos_m, back[0].channel, back[0].verdict) == (1.8e9 + 0.25, 123456.7, 2, "genuine")


def _record(path, lengths, wrap=lambda b: b, other=None):
    """wfl1 frames, one size per channel's length, each wrapped; `other` is a message sent now and then."""
    rng, sent = np.random.default_rng(0), []
    with Writer(path, "ws://x") as w:
        for n in range(1, 121):
            t = 1.8e9 + n / 4
            for ch, bins in enumerate(lengths, 1):
                line = rng.normal(500, 50, bins).clip(0).astype(np.uint16)
                w.write(BINARY, wrap(FORMATS["wfl1"][0](ch, n, t, line, 5.0)), t)
                sent.append((ch, line))
            if other and n % 10 == 0:
                w.write(BINARY, other, t)
    return Recording(path), sent


def test_a_compressed_stream_with_plain_messages_among_it(tmp_path):
    rec, sent = _record(tmp_path / "r", (3000, 3000), gzip.compress, other=b"HLTH" + bytes(range(36)))
    layout, _ = probe.probe(rec)
    assert layout.unwrap == ["zlib"]
    lines = list(layout.lines(rec.frames()))
    assert [(l.channel, l.values.tolist()) for l in lines] == [(ch, v.tolist()) for ch, v in sent]


def test_two_fibres_of_different_lengths(tmp_path):
    rec, sent = _record(tmp_path / "r", (3000, 2000))
    layout, description = probe.probe(rec)
    assert layout.frame_bytes == [4032, 6032] and "count" not in layout.values
    wf = waterfall.decode(rec, layout, tmp_path / "wf")
    assert {ch: wf.info(ch)["bins"] for ch in wf.channels} == {1: 3000, 2: 2000}
    got, _ = wf.window(2, -np.inf, np.inf, sigma=False)
    assert np.array_equal(got, np.vstack([v for ch, v in sent if ch == 2]))


def test_the_channel_of_a_frame_that_does_not_say():
    frame = [type("F", (), {"t": 0.0, "kind": BINARY, "data": bytes(8)})()]
    plain = {"values": {"offset": 0, "dtype": "<u2", "count": 4}}
    assert next(Layout(**plain).lines(frame)).channel == 1
    assert next(Layout(**plain, channel=2).lines(frame)).channel == 2
    counted_from_zero = Layout(values={"offset": 1, "dtype": "|u1", "count": 4},
                               fields=[{"role": "channel", "offset": 0, "dtype": "|u1", "add": 1}])
    assert next(counted_from_zero.lines(frame)).channel == 1


def test_an_alarm_with_nothing_at_its_place_is_kept():
    verdict = model.judge({"clip": {"before_s": 60, "after_s": 0}}, np.zeros((240, 100), np.float32), 4.0, 5.0)
    assert verdict.label == "unsure" and "kept" in verdict.reason


def test_a_websocket_subprotocol_is_negotiated(tmp_path):
    from websockets.sync.server import serve
    with serve(lambda conn: conn.send(conn.subprotocol or "none"), "127.0.0.1", 0, subprotocols=["v12.stomp"]) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.socket.getsockname()[1]
        record.record(f"ws://127.0.0.1:{port}/", tmp_path / "r", seconds=2, say=lambda s: None,
                      headers=[("Sec-WebSocket-Protocol", "v12.stomp")])
        server.shutdown()
    assert [f.data for f in Recording(tmp_path / "r").frames(TEXT)][:1] == [b"v12.stomp"]


def _server(tls: str | None = None):
    """A WebSocket server on 127.0.0.1 that greets each viewer: plain, or TLS as a plant device might speak it."""
    from websockets.sync.server import serve
    ctx = None
    if tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(Path(__file__).with_name("keycert.pem"))
        if tls == "old":                       # TLS 1.2 with only a cipher Python's defaults refuse: no forward secrecy, SHA-1
            ctx.set_ciphers("AES128-SHA:@SECLEVEL=0")
            ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    server = serve(lambda conn: conn.send("hello"), "127.0.0.1", 0, ssl=ctx)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.socket.getsockname()[1]


@pytest.mark.parametrize("given, speaks, route", [("wss", None, ("ws", False)), ("ws", "new", ("wss", False)),
                                                   ("wss", "old", ("wss", True))])
def test_a_websocket_is_reached_however_it_speaks(tmp_path, capsys, given, speaks, route):
    server, port = _server(speaks)
    url = f"{given}://127.0.0.1:{port}/"
    record.record(url, tmp_path / "r", seconds=2, say=lambda s: None, insecure=True)
    server.shutdown()
    assert [f.data for f in Recording(tmp_path / "r").frames(TEXT)][:1] == [b"hello"]
    assert record._ROUTES[url] == route and capsys.readouterr().out.startswith(f"connected as {route[0]}://")


def test_a_websocket_that_cannot_be_reached_says_what_to_do(tmp_path):
    server, port = _server("new")
    with pytest.raises(ConnectionError, match="run again with --insecure"):
        next(record._ws(f"wss://127.0.0.1:{port}/", (), (), insecure=False))
    server.shutdown()
    from websockets.sync.server import serve
    with serve(lambda conn: None, "127.0.0.1", 0, process_request=lambda conn, req: conn.respond(403, "no")) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with pytest.raises(ConnectionError, match="HTTP 403.*Cookie"):
            next(record._ws(f"ws://127.0.0.1:{server.socket.getsockname()[1]}/", (), (), insecure=False))
        server.shutdown()


def _typed(path, spell=lambda key: key, stamp=lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(),
           start_m=260.0, bin_m=4.08, bins=600, bump=(900, 300)):
    """A stream of JSON messages by kind, the signal one saying where its bins lie; a bump at (second, bin)."""
    rng, t0 = np.random.default_rng(0), 1.8e9
    with Writer(path, "ws://x") as w:
        for n in range(4 * 1200):
            t = t0 + n / 4
            for ch in (1, 2):
                line = rng.normal(0.05, 0.005, bins)
                if ch == 2 and bump[0] - 20 <= n / 4 <= bump[0]:
                    line[bump[1] - 2:bump[1] + 3] += 1.0
                shot = {"objectType": "fibreshot", "channel": ch, "time": stamp(t), "binSize": bin_m, "startingPos": start_m,
                        "numAmplitudes": bins, "displayType": "stream", "amplitudes": line.round(5).tolist()}
                w.write(TEXT, json.dumps({spell(k): v for k, v in shot.items()}).encode(), t + 0.2)
            if n % 40 == 0:
                w.write(TEXT, json.dumps({spell("objectType"): "status", "optics": {"laser": {"label": "Laser", "value": 1}}}).encode(), t)
        event = {"objectType": "event", "eventType": "digging", "channel": 2, "position": start_m + bin_m * bump[1],
                 "time": stamp(t0 + bump[0] - 5), "confidence": 0.25, "width": 12.5, "velocity": 0}
        w.write(TEXT, json.dumps({spell(k): v for k, v in event.items()}).encode(), t0 + bump[0] - 4.8)
        w.write(BINARY, b"\x00\x01 not text \xff", t0 + 1)
    return Recording(path), event


def test_dump_writes_every_message_whole(tmp_path):
    rec, event = _typed(tmp_path / "r")
    counts = messages.dump(rec, tmp_path / "d")
    assert counts == {"fibreshot": 9600, "status": 120, "event": 1, "other": 1}
    sent = [json.loads(f.data) for f in rec.frames(TEXT)]
    for kind in ("fibreshot", "status", "event"):
        with open(tmp_path / "d" / f"{kind}.jsonl") as f:
            got = [json.loads(line) for line in f]
        assert all(g.pop("_received") for g in got) and got == [m for m in sent if m["objectType"] == kind]
    assert (tmp_path / "d" / "event.csv").read_text().splitlines()[0].startswith("_received,objectType,eventType,channel,position")
    assert not (tmp_path / "d" / "fibreshot.csv").exists()               # signal is not a table
    assert base64.b64decode(json.loads((tmp_path / "d" / "other.jsonl").read_text())["base64"]) == b"\x00\x01 not text \xff"
    fields = (tmp_path / "d" / "fields.txt").read_text()
    assert "amplitudes: list of float (long)" in fields and "optics.laser.value: number" in fields
    assert "digging" not in fields and "0.25" not in fields              # structure only


@pytest.mark.parametrize("spell, stamp, zone", [
    (lambda k: k, lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat().replace("+00:00", "Z"), 0.0),
    (str.lower, lambda t: dt.datetime.fromtimestamp(t + 19800, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f"), 5.5),
    (lambda k: k.upper()[:3] + "_" + k[3:], lambda t: int(t * 1000), 0.0)])
def test_a_stream_that_says_where_its_own_bins_lie(tmp_path, spell, stamp, zone):
    """Whatever the keys' spelling and however the time is written, an alarm finds its signal and the stream's event."""
    rec, event = _typed(tmp_path / "r", spell, stamp)
    wf = match.read(rec, tmp_path / "m")
    assert wf.channels == [1, 2] and wf.said(2) == (4.08, 260.0)
    assert abs(wf.span(2)[0] - 1.8e9) < 1e-3                                # the frame's own time, its zone found
    alarm = alarms.Alarm(id="A7", t=1.8e9 + 900, pos_m=260.0 + 4.08 * 300, channel=2)
    far = alarms.Alarm(id="A8", t=1.8e9 + 900, pos_m=260.0 + 4.08 * 500, channel=2)
    s = match.match(wf, [alarm, far], tmp_path / "m")
    assert s["fit"] == {} and s["inside_recording"] == 2
    rows = {r["alarm_id"]: r for r in csv.DictReader(open(tmp_path / "m" / "matches.csv"))}
    assert abs(float(rows["A7"]["peak_offset_m"])) <= 2 * 4.08
    assert float(rows["A7"]["peak_sigma"]) > 10 * float(rows["A8"]["peak_sigma"])
    messages.dump(rec, tmp_path / "d")                                      # and paired from the dump, as on site
    assert pair.pair([alarm, far], tmp_path / "d", tmp_path / "p", say=lambda s: None)["paired"] == 1
    rows = {r["alarm_id"]: r for r in csv.DictReader(open(tmp_path / "p" / "pairs.csv"))}
    assert (rows["A7"]["seconds_after_feed_first"], rows["A7"]["metres_apart"], rows["A7"]["feed_kinds"]) == ("5.0", "0", "digging x1")
    assert rows["A8"]["paired"].startswith("no feed event") and int(rows["A8"]["signal_lines"]) > 0
    assert abs(float(rows["A7"]["signal_peak_metres_apart"])) <= 2 * 4.08 and float(rows["A7"]["signal_peak"]) > float(rows["A8"]["signal_peak"])


def test_frames_in_fibre_distance_and_alarms_in_chainage(tmp_path):
    """With --fit the alarms' own places set the scale."""
    rec, _ = _typed(tmp_path / "r")
    wf = match.read(rec, tmp_path / "m")
    wf.forget()
    wf.calibrate(-4.08, 90_000.0, 2)                                        # as a fit would: chainage falling along the fibre
    alarm = alarms.Alarm(id="A7", t=1.8e9 + 900, pos_m=90_000.0 - 4.08 * 300, channel=2)
    assert match.match(wf, [alarm], tmp_path / "m")["with_signal"] == 1


def test_json_signal_among_messages_with_more_fields(tmp_path):
    """An alarm message has more fields than a waterfall line; the signal is still found in the largest message."""
    with Writer(tmp_path / "r", "test") as w:
        for n in range(200):
            w.write(TEXT, json.dumps({"ch": 1 + n % 2, "amplitude": list(range(n, n + 500))}).encode(), 1e9 + n / 8)
            if n % 5 == 0:
                w.write(TEXT, json.dumps({f"field {k}": k for k in range(14)}).encode(), 1e9 + n / 8)
    layout, _ = probe.probe(Recording(tmp_path / "r"))
    assert layout.unwrap == ["json:amplitude"]


def test_inspect_shows_what_a_recording_holds(tmp_path):
    rec, _ = _record(tmp_path / "r", (300,), other=b'{"type": "health"}')
    shown = "\n".join(inspect(rec, show=3))
    assert "632 bytes x120" in shown and "57 46 4c 31" in shown          # the size, and "WFL1" in hex


@pytest.mark.parametrize("slope", [5.0, -5.0])
def test_the_distance_fit_finds_a_fibre_either_way_and_refuses_chance(tmp_path, slope):
    from pids import match
    from pids.layout import Line
    rng, rate, bins, start = np.random.default_rng(3), 4.0, 2000, 120_000.0
    z = rng.normal(0, 1, (int(rate * 900) + 1, bins)).astype(np.float32)     # 15 minutes of noise
    found = []
    for k in range(60):                                                     # an alarm every 15 s, its rise 20 s before
        t, b = 30 + 14 * k, int(rng.integers(50, bins - 50))
        z[int((t - 20) * rate):int(t * rate), b - 2:b + 3] += 12
        other = int(rng.integers(50, bins - 50))                            # and something unrelated elsewhere
        z[int((t - 10) * rate):int(t * rate), other - 2:other + 3] += 12
        found.append(alarms.Alarm(str(k), 1.8e9 + t, start + slope * b + rng.normal(0, 5), 1))
    store = waterfall.Store(tmp_path / "wf")
    for n, row in enumerate(z):
        store.add(Line(1.8e9 + n / rate, 1.8e9 + n / rate, 1, row))
    wf = store.close()
    got, at, share, chance = match.calibrate(wf, 1, found)
    assert abs(got / slope - 1) < 0.01 and abs(at - start) < 3 * abs(slope) and share > 1.5 * chance
    shuffled = [alarms.Alarm(a.id, a.t, p, 1) for a, p in zip(found, rng.permutation([a.pos_m for a in found]))]
    with pytest.raises(ValueError, match="do not agree"):
        match.calibrate(wf, 1, shuffled)


def _feed(folder, lag=0.0, named=True, received=True, stamp=None):
    """A dumped feed of made-up messages: twelve things the fibre saw, each five event messages over forty seconds
    and a bump in the signal, and the alarms an export holds for nine of them, `lag` seconds late."""
    folder.mkdir(parents=True)
    stamp = stamp or (lambda t: dt.datetime.fromtimestamp(t + 19800, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3])
    t0, listed = 1.8e9, []
    with open(folder / "event.jsonl", "w") as ev, open(folder / "fibreshot.jsonl", "w") as sig:
        for n in range(12):
            first, pos = t0 + 600 * n, 260.0 + 4.08 * (300 + 400 * n)
            for k in range(5):
                doc = {"objectType": "event", "eventType": "digging", "channel": 1, "position": pos + k, "confidence": 0.2 * k,
                       "time": stamp(first + 10 * k), "eventTrackUuid": f"track-{n}" if named else ""}
                ev.write(json.dumps({**doc, **({"_received": first + 10 * k + 0.3} if received else {})}) + "\n")
            for k in range(-30, 60):
                amps = [0.1] * 5663
                amps[300 + 400 * n] = 5.0 + k / 100
                doc = {"objectType": "fibreshot", "channel": 1, "time": stamp(first + k), "binSize": 4.08, "startingPos": 260.0,
                       "numAmplitudes": 5663, "displayType": "stream1", "amplitudes": amps}
                sig.write(json.dumps({**doc, **({"_received": first + k + 0.3} if received else {})}) + "\n")
            if n < 9:
                listed.append(alarms.Alarm(id=f"A{n}", t=first + 20 + lag, pos_m=pos + 30, channel=1, type="Digging"))
    (folder / "sent_message.jsonl").write_text('{"action": "subscribe"}\n')
    (folder / "other.jsonl").write_text('{"text": "hello"}\n')
    listed.append(alarms.Alarm(id="NOWHERE", t=t0 + 20 + lag, pos_m=90_000.0, channel=1))        # no feed event at its place
    listed.append(alarms.Alarm(id="LATER", t=t0 + 90_000, pos_m=260.0 + 4.08 * 300, channel=1))   # after the log ends
    listed.append(alarms.Alarm(id="EARLY", t=t0 - 100 + lag, pos_m=260.0 + 4.08 * 300, channel=1))   # before it begins, where it later saw something
    return sorted(listed, key=lambda a: a.t)


@pytest.mark.parametrize("lag, named, received", [(0.0, True, True), (240.0, True, True), (240.0, False, True),
                                                   (-19800.0 + 240, True, True), (240.0, True, False)])
def test_alarms_pair_with_the_feed_however_late_the_export_is(tmp_path, lag, named, received):
    """An export minutes behind the feed, on a clock in another zone, and missing alarms the feed showed."""
    listed = _feed(tmp_path / "dump", lag, named, received)
    s = pair.pair(listed, tmp_path / "dump", tmp_path / "p", say=lambda s: None)
    assert (s["paired"], s["no_feed_event"], s["outside_feed_log"]) == (9, 1, 2), s
    assert (s["feed_tracks"], s["feed_only"]) == (12, 3) and s["feed_zone_hours"] == 5.5
    # how far the alarm's time lies outside its track's forty seconds: nothing, after its end, or before its start
    assert s["clock_offset_s"] == pytest.approx(0 if lag == 0 else lag - 20 if lag > 0 else lag + 20, abs=1), s
    rows = {r["alarm_id"]: r for r in csv.DictReader(open(tmp_path / "p" / "pairs.csv"))}
    assert rows["NOWHERE"]["paired"].startswith("no feed event")
    assert rows["LATER"]["paired"].startswith("outside") and rows["EARLY"]["paired"].startswith("outside") and not rows["EARLY"]["track"]
    assert list(rows["A0"])[:9] == ["alarm_id", "alarm_time", "channel", "pos_m", "type", "verdict", "activity", "paired", "track"]
    for n in range(9):
        r = rows[f"A{n}"]
        assert r["paired"] == "yes" and r["feed_messages"] == "5" and r["feed_kinds"] == "digging x5"
        assert float(r["seconds_after_feed_first"]) == pytest.approx(20 + lag, abs=0.5) and abs(float(r["metres_apart"]) - 28) <= 1
        assert named is False or r["track"] == f"track-{n}"
        assert int(r["signal_lines"]) >= 80 and abs(float(r["signal_peak_metres_apart"]) + 30) <= 4.08
        clip = list(csv.reader(open(tmp_path / "p" / r["signal_file"])))
        assert clip[0][:4] == ["time", "time_unix", "channel", "display"] and len(clip) == 1 + int(r["signal_lines"])
        assert max(float(v) for v in clip[1][4:]) >= 4.7 and clip[1][3] == "stream1"
    alone = list(csv.DictReader(open(tmp_path / "p" / "feed_only.csv")))
    assert [r["messages"] for r in alone] == ["5"] * 3 and {r["export_covers_its_time"] for r in alone} == {"yes"}
    events = list(csv.DictReader(open(tmp_path / "p" / "feed_events.csv")))
    assert len(events) == 60 and sum(bool(r["alarm_ids"]) for r in events) == 45 and "eventType" in events[0]
    assert "paired with a feed event" in pair.lines(s, tmp_path / "p")[1]


def test_pair_says_so_when_nothing_agrees(tmp_path):
    _feed(tmp_path / "dump")
    far = [alarms.Alarm(id="X", t=1.8e9 + 20, pos_m=1e6, channel=1)]
    s = pair.pair(far, tmp_path / "dump", tmp_path / "p", signal=False, say=lambda s: None)
    assert s["paired"] == 0 and s["clock_offset_s"] == 0 and not (tmp_path / "p" / "signal").exists()
    assert any("Few alarms paired" in line for line in pair.lines(s, tmp_path / "p"))
    other = [alarms.Alarm(id=f"B{n}", t=1.8e9 + 600 * n + 20, pos_m=260.0 + 4.08 * (300 + 400 * n), channel=7) for n in range(4)]
    assert pair.pair(other, tmp_path / "dump", tmp_path / "p", say=lambda s: None)["paired"] == 0     # the list calls the fibre 7
    s = pair.pair(other, tmp_path / "dump", tmp_path / "p", any_channel=True, say=lambda s: None)
    rows = list(csv.DictReader(open(tmp_path / "p" / "pairs.csv")))
    assert s["paired"] == 4 and {r["feed_channel"] for r in rows} == {"1"} and all(int(r["signal_lines"]) for r in rows)
    with pytest.raises(ValueError, match="no .jsonl"):
        pair.pair(far, tmp_path / "nothing", tmp_path / "p")
