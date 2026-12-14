#!/usr/bin/env python3
"""Stand-in PIDS controller for tests. Entirely synthetic.

Serves, on one port, what the brief says a controller and its alarm server offer:
  GET /                    a waterfall page that opens the WebSocket below
  GET /export/alarms.csv   the rolling alarm export (title rows, dd/mm dates, GMT+0530)
  GET /truth.json          what really happened (a test-only answer key)
  WS  /ws                  binary waterfall lines, JSON health, JSON alarms

The frame layout is OURS, not the vendor's: nobody outside the plant has seen the
real one. Change LAYOUT below once the real stream has been described.

Needs only `websockets` (pure Python) and the standard library.
"""
import argparse
import array
import asyncio
import csv
import datetime as dt
import http
import io
import json
import math
import random
import struct
import time

from websockets.asyncio.server import serve

MAGIC = b"WFL1"
HEADER = struct.Struct("<4sHHIdIIf")  # magic, version, channel, seq, unix time, start bin, bins, metres per bin
LAYOUT = {
    "header_bytes": HEADER.size,
    "header": "magic[4] version:u16 channel:u16 seq:u32 time:f64 start_bin:u32 bins:u32 bin_m:f32",
    "payload": "bins x u16 little-endian amplitude",
}
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# kind: (share of events, raised as an alarm, field verdict, activity, PIDS's own labels)
KINDS = {
    "train":     (0.30, 1.00, "Nuisance", "Train",                 ["Vehicle", "Vehicle", "Digging"]),
    "vehicle":   (0.20, 0.90, "Nuisance", "Vehicle",               ["Vehicle", "Personnel"]),
    "tractor":   (0.08, 0.90, "Nuisance", "Tractor",               ["Vehicle", "Digging"]),
    "pump":      (0.07, 0.80, "Nuisance", "Pump",                  ["Mechanical", "Digging"]),
    "walk":      (0.10, 0.60, "Nuisance", "Cattle/Walking",        ["Personnel"]),
    "dig":       (0.15, 1.00, "Genuine",  "Manual Digging",        ["Digging", "Digging", "Personnel"]),
    "excavator": (0.10, 1.00, "Genuine",  "Mechanised Excavation", ["Digging", "Mechanical"]),
}


class Scenario:
    """A deterministic timetable of events and the signal each puts on the fibre."""

    def __init__(self, seed, channels, bins, bin_m, rate_hz, every_s, hours, clock_offset_s):
        self.channels, self.bins, self.bin_m, self.rate = channels, bins, bin_m, rate_hz
        self.clock_offset = clock_offset_s
        self.t0 = time.time()
        rnd = random.Random(seed)
        length = bins * bin_m
        self.sites = {
            "train": [length * f for f in (0.12, 0.47, 0.81)],
            "pump": [length * f for f in (0.30, 0.66)],
        }
        # Noise floor: fibre loss makes the far end noisier; a pool of lines stands in for fresh noise.
        self.pool = []
        for _ in range(channels):
            lines = []
            for _ in range(96):
                lines.append(array.array("H", (
                    max(0, int(rnd.gauss(400 + 300 * i / bins, 60 + 60 * i / bins))) for i in range(bins)
                )))
            self.pool.append(lines)
        self.events, self.alarms = [], []
        t, n = 20.0, 0
        names, weights = list(KINDS), [KINDS[k][0] for k in KINDS]
        while t < hours * 3600:
            n += 1
            kind = rnd.choices(names, weights)[0]
            ev = self._event(rnd, n, kind, t, length)
            self.events.append(ev)
            share, p_alarm, verdict, activity, labels = KINDS[kind]
            if rnd.random() < p_alarm:
                self._alarm(rnd, ev, verdict, activity, labels)
            t += rnd.expovariate(1.0 / every_s)
        # A few alarms with nothing behind them, as the plant's "false" class.
        for k in range(max(1, len(self.alarms) // 50)):
            ghost = {"id": 100000 + k, "kind": "none", "channel": rnd.randrange(channels) + 1,
                     "start": rnd.uniform(20, hours * 3600), "pos": rnd.uniform(500, length - 500)}
            self._alarm(rnd, ghost, "False", "", ["Digging", "Personnel"], delay=0)
        self.alarms.sort(key=lambda a: a["t"])

    def _event(self, rnd, n, kind, t, length):
        ev = {"id": n, "kind": kind, "channel": rnd.randrange(self.channels) + 1, "start": round(t, 2)}
        if kind == "train":
            ev.update(pos=rnd.choice(self.sites["train"]), dur=rnd.uniform(40, 70), amp=rnd.uniform(5000, 9000))
        elif kind == "pump":
            ev.update(pos=rnd.choice(self.sites["pump"]), dur=rnd.uniform(240, 600), amp=rnd.uniform(1200, 2200))
        elif kind == "vehicle":
            ev.update(pos=rnd.uniform(1000, length - 2000), dur=rnd.uniform(40, 70),
                      speed=rnd.choice((-1, 1)) * rnd.uniform(10, 20), amp=rnd.uniform(1500, 3500))
        elif kind == "tractor":
            ev.update(pos=rnd.uniform(1000, length - 2000), dur=rnd.uniform(150, 300),
                      speed=rnd.choice((-1, 1)) * rnd.uniform(1.5, 3), amp=rnd.uniform(2000, 3500))
        elif kind == "walk":
            ev.update(pos=rnd.uniform(1000, length - 1000), dur=rnd.uniform(60, 180),
                      speed=rnd.choice((-1, 1)) * rnd.uniform(0.6, 1.4), amp=rnd.uniform(700, 1400))
        else:  # dig, excavator: strikes at one spot
            gap = (1.2, 3.0) if kind == "dig" else (4.0, 7.0)
            dur = rnd.uniform(150, 260)
            strikes, s = [], rnd.uniform(0, 2)
            while s < dur:
                if rnd.random() > 0.12:  # the digger rests now and then
                    strikes.append(round(s, 2))
                s += rnd.uniform(*gap)
            ev.update(pos=rnd.uniform(800, length - 800), dur=dur, strikes=strikes,
                      amp=rnd.uniform(2500, 5000) if kind == "dig" else rnd.uniform(6000, 10000))
        ev["pos"] = round(ev["pos"], 1)
        ev["dur"] = round(ev["dur"], 1)
        return ev

    def _alarm(self, rnd, ev, verdict, activity, labels, delay=None):
        if delay is None:
            delay = rnd.uniform(20, 40) if ev["kind"] in ("dig", "excavator") else rnd.uniform(5, 15)
        if rnd.random() < 0.09:
            verdict, activity = "", ""  # the plant's "unclassified"
        self.alarms.append({
            "id": 500000 + len(self.alarms) + 1, "event": ev["id"], "kind": ev["kind"],
            "t": ev["start"] + delay, "channel": ev["channel"],
            "pos": ev["pos"] + rnd.gauss(0, 15), "type": rnd.choice(labels),
            "verdict": verdict, "activity": activity,
            "threat": rnd.choice(("Low", "Medium", "High")),
        })

    def line(self, channel, t):
        """One waterfall line for a channel at t seconds after the start."""
        out = array.array("H", random.choice(self.pool[channel - 1]))
        for ev in self.events:
            if ev["channel"] != channel or not (ev["start"] <= t <= ev["start"] + ev["dur"]):
                continue
            self._paint(out, ev, t - ev["start"])
        return out

    def _paint(self, out, ev, age):
        kind, amp, bm = ev["kind"], ev["amp"], self.bin_m
        centre, half, gain = ev["pos"], 10.0, 1.0
        if kind == "train":
            half = 300.0
            gain = math.exp(-((age - ev["dur"] / 2) / (ev["dur"] / 4)) ** 2) * (0.75 + 0.25 * math.sin(age * 9.0))
        elif kind in ("vehicle", "tractor", "walk"):
            centre += ev["speed"] * age
            half = {"vehicle": 12.0, "tractor": 15.0, "walk": 6.0}[kind]
            if kind == "walk" and random.random() < 0.55:
                return  # footsteps come and go
        elif kind == "pump":
            gain = 0.9 + 0.1 * math.sin(age * 2.0)
        else:
            half = 8.0 if kind == "dig" else 20.0
            hit = any(abs(age - s) < 0.6 / self.rate * 2 for s in ev["strikes"])
            gain = 1.0 if hit else (0.18 if kind == "excavator" else 0.0)  # the engine hums between strikes
            if gain == 0.0:
                return
        lo = max(0, int((centre - 2 * half) / bm))
        hi = min(self.bins - 1, int((centre + 2 * half) / bm))
        for b in range(lo, hi + 1):
            d = (b * bm - centre) / half
            v = out[b] + int(amp * gain * math.exp(-d * d) * random.uniform(0.7, 1.0))
            out[b] = v if v < 65535 else 65535

    # --- what the alarm server would show -------------------------------------------------
    def raised(self, now):
        return [a for a in self.alarms if a["t"] <= now - self.t0]

    def alarm_record(self, a):
        when = dt.datetime.fromtimestamp(self.t0 + a["t"] + self.clock_offset, IST)
        km = a["pos"] / 1000.0
        return {
            "Alarm ID": a["id"],
            "Alarm Time": when.strftime("%d/%m/%Y %H:%M:%S") + " GMT+0530",
            "Alarm Type": a["type"],
            "Status": "Resolved" if a["verdict"] else "Open",
            "Threat Level": a["threat"],
            "Chainage (km)": "%.3f" % km,
            "Fibre Line": "U07-CH%d" % a["channel"],
            "Position": "KM %d + %03d" % (int(km), int((km % 1) * 1000)),
            "Latitude": "%.6f" % (26.20 + km * 0.0031),
            "Longitude": "%.6f" % (73.00 + km * 0.0042),
            "Unit": "U07",
            "Acknowledge Comment": "Informed line walker" if a["verdict"] else "",
            "Resolve Comment": a["activity"],
            "Escalation Time": (when + dt.timedelta(minutes=5)).strftime("%d/%m/%Y %H:%M:%S") + " GMT+0530",
            "Classification": a["verdict"],
        }

    def alarms_csv(self, now):
        rows = [self.alarm_record(a) for a in self.raised(now)]
        buf = io.StringIO()
        buf.write("PIDS Alarm Report (synthetic test data)\r\n")
        buf.write("Generated,%s\r\n\r\n" % dt.datetime.fromtimestamp(now, IST).strftime("%d/%m/%Y %H:%M:%S"))
        w = csv.DictWriter(buf, fieldnames=list(self.alarm_record(self.alarms[0])), lineterminator="\r\n")
        w.writeheader()
        w.writerows(rows)
        return buf.getvalue()

    def truth(self):
        return {"t0": self.t0, "clock_offset_s": self.clock_offset, "bin_m": self.bin_m, "bins": self.bins,
                "rate_hz": self.rate, "channels": self.channels, "layout": LAYOUT,
                "events": self.events, "alarms": self.alarms}


PAGE = """<!doctype html><meta charset=utf-8><title>Waterfall (synthetic)</title>
<style>body{margin:0;background:#111;color:#ccc;font:13px sans-serif}canvas{display:block;width:100vw;image-rendering:pixelated}</style>
<div id=s>connecting</div><canvas id=c width=1600 height=600></canvas>
<script>
const c=document.getElementById('c'),g=c.getContext('2d'),ws=new WebSocket('ws://'+location.host+'/ws');
ws.binaryType='arraybuffer';
ws.onopen=()=>ws.send(JSON.stringify({action:'subscribe',stream:'waterfall',channels:[1]}));
ws.onmessage=e=>{if(typeof e.data==='string'){document.getElementById('s').textContent=e.data.slice(0,160);return}
 const v=new DataView(e.data),n=v.getUint32(24,true),a=new Uint16Array(e.data,HEADER,n),w=c.width,k=n/w;
 g.drawImage(c,0,1);const im=g.createImageData(w,1);
 for(let x=0;x<w;x++){let m=0;for(let j=Math.floor(x*k);j<(x+1)*k;j++)if(a[j]>m)m=a[j];
  const q=Math.min(255,m/24);im.data.set([q,Math.max(0,q*2-255),255-q,255],x*4)}
 g.putImageData(im,0,0)};
</script>""".replace("HEADER", str(HEADER.size))


async def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--channels", type=int, default=2)
    ap.add_argument("--bins", type=int, default=8000, help="values per line (8000 x 5 m = 40 km)")
    ap.add_argument("--bin-m", type=float, default=5.0)
    ap.add_argument("--rate", type=float, default=4.0, help="waterfall lines per second, per channel")
    ap.add_argument("--every", type=float, default=15.0, help="mean seconds between events")
    ap.add_argument("--hours", type=float, default=24.0)
    ap.add_argument("--clock-offset", type=float, default=7.0, help="alarm server clock minus controller clock")
    a = ap.parse_args()
    sc = Scenario(a.seed, a.channels, a.bins, a.bin_m, a.rate, a.every, a.hours, a.clock_offset)
    clients = {}  # connection -> {"waterfall": set(channels), "alarms": bool}

    def process_request(conn, request):
        path = request.path.split("?")[0]
        if path == "/ws":
            return None
        body, ctype = None, "text/plain; charset=utf-8"
        if path == "/":
            body, ctype = PAGE, "text/html; charset=utf-8"
        elif path == "/export/alarms.csv":
            body, ctype = sc.alarms_csv(time.time()), "text/csv; charset=utf-8"
        elif path == "/truth.json":
            body, ctype = json.dumps(sc.truth()), "application/json"
        if body is None:
            return conn.respond(http.HTTPStatus.NOT_FOUND, "not found\n")
        r = conn.respond(http.HTTPStatus.OK, body)
        del r.headers["Content-Type"]
        r.headers["Content-Type"] = ctype
        return r

    async def handler(conn):
        clients[conn] = {"waterfall": set(), "alarms": False}
        try:
            async for msg in conn:  # nothing streams until the page subscribes, as a browser would
                try:
                    m = json.loads(msg)
                except (ValueError, TypeError):
                    continue
                if m.get("action") == "subscribe":
                    if m.get("stream") == "waterfall":
                        clients[conn]["waterfall"] = set(m.get("channels") or range(1, sc.channels + 1))
                    elif m.get("stream") == "alarms":
                        clients[conn]["alarms"] = True
        finally:
            clients.pop(conn, None)

    async def send(conn, data):
        try:
            await asyncio.wait_for(conn.send(data), 5)
        except Exception:
            clients.pop(conn, None)

    async def pump():
        seq = [0] * sc.channels
        sent_alarms, last_health, n = 0, 0.0, 0
        start = time.monotonic()
        while True:
            n += 1
            await asyncio.sleep(max(0, start + n / sc.rate - time.monotonic()))
            now = time.time()
            for ch in range(1, sc.channels + 1):
                seq[ch - 1] += 1
                if not any(ch in c["waterfall"] for c in clients.values()):
                    continue
                line = sc.line(ch, now - sc.t0)
                frame = HEADER.pack(MAGIC, 1, ch, seq[ch - 1], now, 0, sc.bins, sc.bin_m) + line.tobytes()
                await asyncio.gather(*(send(c, frame) for c, s in list(clients.items()) if ch in s["waterfall"]))
            up = sc.raised(now)
            for al in up[sent_alarms:]:
                text = json.dumps({"type": "alarm", **sc.alarm_record(al)})
                await asyncio.gather(*(send(c, text) for c, s in list(clients.items()) if s["alarms"]))
            sent_alarms = len(up)
            if now - last_health >= 5:
                last_health = now
                text = json.dumps({"type": "health", "unit": "U07", "laser_ok": True, "fibre_break_m": None,
                                   "temp_c": round(41 + math.sin(now / 60), 1), "ts": now})
                await asyncio.gather(*(send(c, text) for c in list(clients)))

    async with serve(handler, a.host, a.port, process_request=process_request, compression=None, max_size=2 ** 16):
        print("controller on %s:%d, %d events and %d alarms over %.0f h" % (
            a.host, a.port, len(sc.events), len(sc.alarms), a.hours), flush=True)
        await pump()


if __name__ == "__main__":
    asyncio.run(main())
