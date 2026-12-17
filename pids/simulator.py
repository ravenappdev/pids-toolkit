"""A stand-in controller, entirely synthetic, for testing without the plant.

It offers what a controller and its alarm server are said to offer:

    GET /                    a waterfall page that opens the WebSocket below
    GET /export/alarms.csv   the rolling alarm export (title rows, dd/mm dates, GMT+0530)
    GET /latest              the newest frame of channel 1, for a page that polls
    GET /truth.json          what really happened: a test-only answer key
    WS  /ws                  waterfall frames, JSON health and JSON alarms, once subscribed
    TCP and UDP              the same frames with no message boundaries, when asked for

The frame formats are OURS. Nobody outside the plant has seen the vendor's; several are
offered so the probe is tested on formats it was not written around. Runs on Python 3.9.
"""

from __future__ import annotations

import asyncio
import base64
import csv
import datetime as dt
import io
import json
import math
import socket
import struct
import threading
import time
import zlib

import numpy as np

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# kind: share of events, chance the PIDS raises an alarm, field verdict, activity, the PIDS's own labels
KINDS = {
    "train":     (0.30, 1.00, "Nuisance", "Train",                 ("Vehicle", "Vehicle", "Digging")),
    "vehicle":   (0.20, 0.90, "Nuisance", "Vehicle",               ("Vehicle", "Personnel")),
    "tractor":   (0.08, 0.90, "Nuisance", "Tractor",               ("Vehicle", "Digging")),
    "pump":      (0.07, 0.80, "Nuisance", "Pump",                  ("Mechanical", "Digging")),
    "walk":      (0.10, 0.60, "Nuisance", "Cattle/Walking",        ("Personnel",)),
    "dig":       (0.15, 1.00, "Genuine",  "Manual Digging",        ("Digging", "Digging", "Personnel")),
    "excavator": (0.10, 1.00, "Genuine",  "Mechanised Excavation", ("Digging", "Mechanical")),
}

WFL1 = struct.Struct("<4sHHIdIIf")   # magic, version, channel, counter, time, first bin, bins, metres per bin
F32BE = struct.Struct(">4sIB3xQI")   # magic, counter, channel, time in ms, bins
I16Z = struct.Struct("<BId")         # channel, counter, time; then the whole frame is zlib-compressed


def _wfl1(ch, seq, t, line, bin_m):
    return WFL1.pack(b"WFL1", 1, ch, seq, t, 0, len(line), bin_m) + line.astype("<u2").tobytes()


def _f32be(ch, seq, t, line, bin_m):
    return F32BE.pack(b"DASF", seq, ch, int(t * 1000), len(line)) + (line / 16.0).astype(">f4").tobytes()


def _i16zlib(ch, seq, t, line, bin_m):
    centred = (line.astype(np.int32) - 600).clip(-32768, 32767).astype("<i2")
    return zlib.compress(I16Z.pack(ch, seq, t) + centred.tobytes(), 1)


def _json(ch, seq, t, line, bin_m):
    return json.dumps({"type": "waterfall", "ch": ch, "seq": seq, "ts": int(t * 1000), "amplitude": line.tolist()})


def _jsonb64(ch, seq, t, line, bin_m):
    small = (line >> 4).clip(0, 255).astype(np.uint8)
    return json.dumps({"type": "waterfall", "channel": ch, "timestamp": t,
                       "data": base64.b64encode(small.tobytes()).decode()})


def _stamp(t):
    """A time as a controller that keeps local time writes it: no zone."""
    return dt.datetime.fromtimestamp(t, IST).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]


def _typed(ch, seq, t, line, bin_m):
    """JSON messages that name their kind, the signal one saying where its own bins lie."""
    return json.dumps({"objectType": "fibreshot", "objectTypeVersion": 1, "channel": ch, "time": _stamp(t),
                       "binSize": bin_m, "startingPos": 0.0, "numAmplitudes": len(line), "displayType": "stream",
                       "amplitudes": (line / 1000.0).round(4).tolist()})


# name: encoder, then what a correct probe must find (unwrap steps, value offset, value dtype)
FORMATS = {
    "wfl1":    (_wfl1,    [],                         WFL1.size,  "<u2"),
    "f32be":   (_f32be,   [],                         F32BE.size, ">f4"),
    "i16zlib": (_i16zlib, ["zlib"],                   I16Z.size,  "<i2"),
    "json":    (_json,    ["json:amplitude"],         None,       None),
    "jsonb64": (_jsonb64, ["json:data", "base64"],    0,          "|u1"),
    "typed":   (_typed,   ["json:amplitudes"],        None,       None),
}


class Scenario:
    """A timetable of events, the signal each puts on the fibre, and the alarms the PIDS raises."""

    def __init__(self, seed=7, channels=2, bins=8000, bin_m=5.0, rate=4.0, every=15.0, hours=24.0,
                 clock_offset=7.0, t0=None, station_m=None):
        self.channels, self.bins, self.bin_m, self.rate = channels, bins, bin_m, rate
        self.clock_offset, self.station_m = clock_offset, station_m
        self.t0 = time.time() if t0 is None else t0
        self.rng = np.random.default_rng(seed)
        rnd = np.random.default_rng(seed + 1)
        x = np.arange(bins) / bins
        self.floor = (400 + 300 * x).astype(np.float32)      # fibre loss: the far end is noisier
        self.sigma = (60 + 60 * x).astype(np.float32)
        length = bins * bin_m
        sites = {"train": [length * f for f in (0.12, 0.47, 0.81)], "pump": [length * f for f in (0.30, 0.66)]}
        self.events, self.alarms = [], []
        names = list(KINDS)
        weights = np.array([KINDS[k][0] for k in names])
        t, n = 20.0, 0
        while t < hours * 3600:
            n += 1
            kind = names[rnd.choice(len(names), p=weights / weights.sum())]
            ev = self._event(rnd, n, kind, t, length, sites)
            self.events.append(ev)
            if rnd.random() < KINDS[kind][1]:
                self._alarm(rnd, ev)
            t += rnd.exponential(every)
        for k in range(max(1, len(self.alarms) // 50)):       # alarms with nothing behind them
            ghost = {"id": 100000 + k, "kind": "none", "channel": int(rnd.integers(channels)) + 1,
                     "start": float(rnd.uniform(20, hours * 3600)), "pos": float(rnd.uniform(500, length - 500))}
            self._alarm(rnd, ghost)
        self.alarms.sort(key=lambda a: a["t"])
        self._span = np.array([[e["start"], e["start"] + e["dur"], e["channel"]] for e in self.events])

    def _event(self, rnd, n, kind, t, length, sites):
        u = lambda a, b: float(rnd.uniform(a, b))
        way = lambda: 1.0 if rnd.random() < 0.5 else -1.0
        ev = {"id": n, "kind": kind, "channel": int(rnd.integers(self.channels)) + 1, "start": round(t, 2)}
        if kind == "train":
            ev.update(pos=sites["train"][int(rnd.integers(3))], dur=u(40, 70), amp=u(5000, 9000))
        elif kind == "pump":
            ev.update(pos=sites["pump"][int(rnd.integers(2))], dur=u(240, 600), amp=u(1200, 2200))
        elif kind == "vehicle":
            ev.update(pos=u(1000, length - 2000), dur=u(40, 70), speed=way() * u(10, 20), amp=u(1500, 3500))
        elif kind == "tractor":
            ev.update(pos=u(1000, length - 2000), dur=u(150, 300), speed=way() * u(1.5, 3), amp=u(2000, 3500))
        elif kind == "walk":
            ev.update(pos=u(1000, length - 1000), dur=u(60, 180), speed=way() * u(0.6, 1.4), amp=u(700, 1400))
        else:                                                 # dig, excavator: strikes at one spot
            gap = (1.2, 3.0) if kind == "dig" else (4.0, 7.0)
            dur, strikes, s = u(150, 260), [], u(0, 2)
            while s < dur:
                if rnd.random() > 0.12:                       # the digger rests now and then
                    strikes.append(round(s, 2))
                s += u(*gap)
            ev.update(pos=u(800, length - 800), dur=dur, strikes=strikes,
                      amp=u(2500, 5000) if kind == "dig" else u(6000, 10000))
        ev["pos"], ev["dur"] = round(ev["pos"], 1), round(ev["dur"], 1)
        return ev

    def _alarm(self, rnd, ev):
        share, chance, verdict, activity, labels = KINDS.get(ev["kind"], (0, 1, "False", "", ("Digging", "Personnel")))
        # The PIDS alarms once it has seen enough: several strikes of a dig, a train well on its way.
        delay = {"none": 0.0, "dig": float(rnd.uniform(20, 40)), "excavator": float(rnd.uniform(20, 40)),
                 "train": float(rnd.uniform(0.35, 0.6)) * ev.get("dur", 0)}.get(ev["kind"], float(rnd.uniform(8, 20)))
        if rnd.random() < 0.09:
            verdict, activity = "", ""                        # the plant's "unclassified"
        self.alarms.append({
            "id": 500000 + len(self.alarms) + 1, "event": ev["id"], "kind": ev["kind"], "t": ev["start"] + delay,
            "channel": ev["channel"], "pos": ev["pos"] + ev.get("speed", 0.0) * delay + float(rnd.normal(0, 15)),
            "type": labels[int(rnd.integers(len(labels)))], "verdict": verdict, "activity": activity,
            "threat": ("Low", "Medium", "High")[int(rnd.integers(3))]})

    def line(self, channel, t):
        """One waterfall line for a channel, t seconds after the start."""
        out = self.rng.normal(self.floor, self.sigma).astype(np.float32)
        s = self._span
        for i in np.flatnonzero((s[:, 0] <= t) & (t <= s[:, 1]) & (s[:, 2] == channel)):
            self._paint(out, self.events[i], t - self.events[i]["start"])
        return out.clip(0, 65535).astype(np.uint16)

    def _paint(self, out, ev, age):
        kind, centre, half, gain = ev["kind"], ev["pos"], 10.0, 1.0
        if kind == "train":
            half = 300.0
            gain = math.exp(-((age - ev["dur"] / 2) / (ev["dur"] / 4)) ** 2) * (0.75 + 0.25 * math.sin(age * 9.0))
        elif kind in ("vehicle", "tractor", "walk"):
            centre += ev["speed"] * age
            half = {"vehicle": 12.0, "tractor": 15.0, "walk": 6.0}[kind]
            if kind == "walk" and self.rng.random() < 0.55:
                return                                        # footsteps come and go
        elif kind == "pump":
            gain = 0.9 + 0.1 * math.sin(age * 2.0)
        else:
            half = 8.0 if kind == "dig" else 20.0
            hit = any(abs(age - s) <= 0.5 / self.rate for s in ev["strikes"])
            gain = 1.0 if hit else (0.18 if kind == "excavator" else 0.0)   # the engine hums between strikes
            if not gain:
                return
        lo = max(0, int((centre - 2 * half) / self.bin_m))
        hi = min(self.bins, int((centre + 2 * half) / self.bin_m) + 1)
        if hi > lo:
            d = (np.arange(lo, hi) * self.bin_m - centre) / half
            out[lo:hi] += ev["amp"] * gain * np.exp(-d * d) * self.rng.uniform(0.7, 1.0, hi - lo)

    def chainage(self, channel, pos):
        """Where an alarm says it is: the distance along the fibre, or with a station, the pipeline's chainage."""
        if self.station_m is None:
            return pos
        return self.station_m + (pos if channel % 2 else -pos)     # channel 1 up the pipeline, channel 2 down it

    def raised(self, t):
        return [a for a in self.alarms if a["t"] <= t]

    def alarm_record(self, a):
        when = dt.datetime.fromtimestamp(self.t0 + a["t"] + self.clock_offset, IST)
        stamp = lambda d: d.strftime("%d/%m/%Y %H:%M:%S") + " GMT+0530"
        km = self.chainage(a["channel"], a["pos"]) / 1000.0
        return {
            "Alarm ID": a["id"], "Alarm Time": stamp(when), "Alarm Type": a["type"],
            "Status": "Resolved" if a["verdict"] else "Open", "Threat Level": a["threat"],
            "Chainage (km)": "%.3f" % km, "Fibre Line": "U07-CH%d" % a["channel"],
            "Position": "KM %d + %03d" % (int(km), int((km % 1) * 1000)),
            "Latitude": "%.6f" % (10.00 + km * 0.0031), "Longitude": "%.6f" % (20.00 + km * 0.0042), "Unit": "U07",
            "Acknowledge Comment": "Informed line walker" if a["verdict"] else "",
            "Resolve Comment": a["activity"], "Escalation Time": stamp(when + dt.timedelta(minutes=5)),
            "Classification": a["verdict"]}

    def alarms_csv(self, t):
        buf = io.StringIO()
        buf.write("PIDS Alarm Report (synthetic test data)\r\nGenerated,%s\r\n\r\n" % dt.datetime.fromtimestamp(
            self.t0 + t, IST).strftime("%d/%m/%Y %H:%M:%S"))
        w = csv.DictWriter(buf, fieldnames=list(self.alarm_record(self.alarms[0])), lineterminator="\r\n")
        w.writeheader()
        w.writerows(self.alarm_record(a) for a in self.raised(t))
        return buf.getvalue()

    def truth(self):
        return {"t0": self.t0, "clock_offset_s": self.clock_offset, "bin_m": self.bin_m, "station_m": self.station_m,
                "bins": self.bins,
                "rate_hz": self.rate, "channels": self.channels, "events": self.events, "alarms": self.alarms}


PAGE = """<!doctype html><meta charset=utf-8><title>Waterfall (synthetic)</title>
<style>body{margin:0;background:#111;color:#ccc;font:13px sans-serif;overflow:hidden}
#s{height:16px;overflow:hidden;white-space:nowrap}
canvas{display:block}#b{width:100vw;height:10px;margin-top:4px}</style>
<div id=s>connecting</div><canvas id=c></canvas><canvas id=b width=256 height=1></canvas>
<script>
const rgb=q=>[q,Math.max(0,q*2-255),255-q,255];
const c=document.getElementById('c'),b=document.getElementById('b').getContext('2d');
c.width=innerWidth;c.height=innerHeight-32;const g=c.getContext('2d');   // one line of signal is one row of screen pixels
const bar=b.createImageData(256,1);for(let q=0;q<256;q++)bar.data.set(rgb(q),q*4);b.putImageData(bar,0,0);
const ws=new WebSocket('ws://'+location.host+'/ws');ws.binaryType='arraybuffer';
ws.onopen=()=>ws.send(JSON.stringify({action:'subscribe',stream:'waterfall',channels:[1]}));
ws.onmessage=e=>{if(typeof e.data==='string'){document.getElementById('s').textContent=e.data.slice(0,160);return}
 const v=new DataView(e.data),n=v.getUint32(24,true),a=new Uint16Array(e.data,HEADER,n),w=c.width,k=n/w;
 g.drawImage(c,0,1);const im=g.createImageData(w,1);
 for(let x=0;x<w;x++){let m=0;for(let j=Math.floor(x*k);j<(x+1)*k;j++)if(a[j]>m)m=a[j];im.data.set(rgb(Math.min(255,m/24)),x*4)}
 g.putImageData(im,0,0)};
</script>""".replace("HEADER", str(WFL1.size))


class Controller:
    """Serves a scenario. `speed` runs its clock faster than the wall's, for short tests."""

    def __init__(self, scenario, fmt="wfl1", speed=1.0):
        self.sc, self.encode, self.speed, self.typed = scenario, FORMATS[fmt][0], speed, fmt == "typed"
        self.port = self.tcp_port = None
        self._latest, self._polled = b"", -1e9
        self._stop = None

    def now(self):
        return (time.monotonic() - self._m0) * self.speed

    def _http(self, conn, request):
        from websockets.datastructures import Headers
        from websockets.http11 import Response
        path = request.path.split("?")[0]
        if path == "/ws":
            return None
        if path == "/latest":
            self._polled = time.monotonic()
        pages = {
            "/": lambda: (PAGE.encode(), "text/html; charset=utf-8"),
            "/export/alarms.csv": lambda: (self.sc.alarms_csv(self.now()).encode(), "text/csv; charset=utf-8"),
            "/truth.json": lambda: (json.dumps(self.sc.truth()).encode(), "application/json"),
            "/latest": lambda: (self._latest, "application/octet-stream"),
        }
        if path not in pages:
            return Response(404, "Not Found", Headers({"Content-Length": "0"}), b"")
        body, ctype = pages[path]()
        return Response(200, "OK", Headers({"Content-Type": ctype, "Content-Length": str(len(body))}), body)

    async def _client(self, conn):
        self._ws[conn] = {"waterfall": set(), "alarms": False}
        try:
            async for msg in conn:                            # nothing streams until the page subscribes
                try:
                    m = json.loads(msg)
                except (ValueError, TypeError):
                    continue
                if m.get("action") == "subscribe" and m.get("stream") == "waterfall":
                    self._ws[conn]["waterfall"] = set(m.get("channels") or range(1, self.sc.channels + 1))
                elif m.get("action") == "subscribe" and m.get("stream") == "alarms":
                    self._ws[conn]["alarms"] = True
        except Exception:                                     # a client that vanishes is not our error
            pass
        finally:
            self._ws.pop(conn, None)

    async def _tcp_client(self, reader, writer):
        self._tcp.add(writer)
        try:
            await reader.read()                               # until the client leaves
        finally:
            self._tcp.discard(writer)

    async def _send(self, conn, data):
        try:
            await asyncio.wait_for(conn.send(data), 5)
        except Exception:
            self._ws.pop(conn, None)

    async def _pump(self, udp):
        sc, seq, sent, health, n = self.sc, [0] * self.sc.channels, 0, -10.0, 0
        while not self._stop.is_set():
            n += 1
            await asyncio.sleep(max(0.0, self._m0 + n / (sc.rate * self.speed) - time.monotonic()))
            t = n / sc.rate
            for ch in range(1, sc.channels + 1):
                seq[ch - 1] += 1
                ws = [c for c, s in list(self._ws.items()) if ch in s["waterfall"]]
                polled = ch == 1 and time.monotonic() - self._polled < 5
                if not (ws or self._tcp or udp or polled):
                    continue
                frame = self.encode(ch, seq[ch - 1], sc.t0 + t, sc.line(ch, t), sc.bin_m)
                raw = frame.encode() + b"\n" if isinstance(frame, str) else frame
                if ch == 1:
                    self._latest = raw
                await asyncio.gather(*(self._send(c, frame) for c in ws))
                for w in list(self._tcp):
                    w.write(raw)
                if udp:
                    udp[0].sendto(raw, udp[1])
            up = sc.raised(t)
            for a in up[sent:]:
                if self.typed:                                # the controller's own event, a little before the alarm
                    text = json.dumps({"objectType": "event", "objectTypeVersion": 1, "eventType": a["type"].lower(),
                                       "channel": a["channel"], "position": round(a["pos"], 3),
                                       "time": _stamp(sc.t0 + a["t"] - 3), "confidence": 0.5, "width": 12.0,
                                       "velocity": 0, "eventTrackUuid": f"00000000-0000-4000-8000-{a['event']:012d}"})
                    await asyncio.gather(*(self._send(c, text) for c in list(self._ws)))
                text = json.dumps({"type": "alarm", **sc.alarm_record(a)})
                await asyncio.gather(*(self._send(c, text) for c, s in list(self._ws.items()) if s["alarms"]))
            sent = len(up)
            if t - health >= 5:
                health = t
                text = json.dumps({"type": "health", "unit": "U07", "laser_ok": True, "fibre_break_m": None,
                                   "temp_c": round(41 + math.sin(t / 60), 1), "ts": sc.t0 + t})
                if self.typed:
                    text = json.dumps({"objectType": "status", "objectTypeVersion": 1, "optics": {
                        "label": "Optics", "laser": {"label": "Laser status", "type": "number", "units": "", "value": 1}}})
                await asyncio.gather(*(self._send(c, text) for c in list(self._ws)))

    async def serve(self, host="127.0.0.1", port=8080, tcp_port=None, udp=None, ready=None):
        from websockets.asyncio.server import serve
        self._ws, self._tcp, self._stop = {}, set(), asyncio.Event()
        self._loop = asyncio.get_running_loop()
        target = (socket.socket(socket.AF_INET, socket.SOCK_DGRAM), udp) if udp else None
        async with serve(self._client, host, port, process_request=self._http, compression=None,
                         max_size=2 ** 16) as server:
            self.port = server.sockets[0].getsockname()[1]
            tcp = await asyncio.start_server(self._tcp_client, host, tcp_port) if tcp_port is not None else None
            self.tcp_port = tcp.sockets[0].getsockname()[1] if tcp else None
            self._m0 = time.monotonic()
            if ready:
                ready.set()
            try:
                await self._pump(target)
            finally:
                if tcp:
                    tcp.close()

    def start(self, **kw):
        """Serve from a background thread; returns once the ports are open."""
        ready = threading.Event()
        self._thread = threading.Thread(target=lambda: asyncio.run(self.serve(ready=ready, **kw)), daemon=True)
        self._thread.start()
        if not ready.wait(15):
            raise RuntimeError("the simulator did not start")
        return self

    def stop(self):
        self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(5)


def simulate(host="127.0.0.1", port=8080, fmt="wfl1", speed=1.0, tcp=None, udp=None, **scenario):
    """Run a controller until interrupted."""
    sc = Scenario(**scenario)
    ctl = Controller(sc, fmt, speed)
    target = (udp.rsplit(":", 1)[0], int(udp.rsplit(":", 1)[1])) if udp else None
    print("controller on %s:%d, format %s, %d events and %d alarms on the timetable" % (
        host, port, fmt, len(sc.events), len(sc.alarms)), flush=True)
    try:
        asyncio.run(ctl.serve(host, port, tcp, target))
    except KeyboardInterrupt:
        pass
