"""The toolkit's tests. The self-test is the main one: it walks every step against the simulator."""

import datetime as dt
import gzip
import io
import threading

import numpy as np
import pytest

from pids import alarms, guard, model, probe, record, screen, waterfall
from pids.layout import Layout
from pids.recording import BINARY, IMAGE, TEXT, Recording, Writer, inspect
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


def test_inspect_shows_what_a_recording_holds(tmp_path):
    rec, _ = _record(tmp_path / "r", (300,), other=b'{"type": "health"}')
    shown = "\n".join(inspect(rec, show=3))
    assert "632 bytes x120" in shown and "57 46 4c 31" in shown          # the size, and "WFL1" in hex


def test_a_sideways_screen(tmp_path):
    """Time running across and distance down, newest at the right."""
    rng = np.random.default_rng(1)
    shown = rng.random((400, 120)).astype(np.float32)                       # 400 lines of 120 pixels
    scale = screen.scale_from_name("viridis")
    from PIL import Image
    with Writer(tmp_path / "s", "screen") as w:
        for k, end in enumerate(range(200, 401, 8)):
            picture = scale[(shown[end - 200:end].T * 255).astype(int)]     # distance down, time across
            png = io.BytesIO()
            Image.fromarray(picture.astype(np.uint8)).save(png, "PNG")
            w.write(IMAGE, png.getvalue(), float(end))
    back = screen.decode(Recording(tmp_path / "s"), tmp_path / "wf", box=(0, 0, 200, 120), cmap="viridis", sideways=True)
    got, when = back.window(1, -np.inf, np.inf, sigma=False)
    want = shown[400 - len(got):]
    assert len(got) >= 390 and np.corrcoef(got.ravel(), want.ravel())[0, 1] > 0.99


def test_screen_pictures_with_no_scale_given_save_one_to_measure(tmp_path):
    with Writer(tmp_path / "s", "screen") as w:
        w.write(IMAGE, b"\x89PNG fake", 0.0)
    with pytest.raises(ValueError, match="Paint"):
        screen.decode(Recording(tmp_path / "s"), tmp_path / "wf")
    assert (tmp_path / "wf" / "first_picture.png").read_bytes() == b"\x89PNG fake"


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
