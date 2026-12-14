"""Record a source exactly as it arrives, understanding none of it.

    ws://host/path     a WebSocket, as the waterfall page opens it (wss:// too)
    http://host/path   an address fetched over and over, for a page that polls (https:// too)
    tcp://host:port    a plain byte stream
    udp://:port        datagrams sent or broadcast to this desktop
    screen             pictures of this desktop's own screen, when the stream cannot be reached

Read-only: it sends nothing but the messages the page itself sends to subscribe (`send`).
"""

from __future__ import annotations

import http.client
import socket
import ssl
import time
from urllib.parse import urlsplit

from . import guard, say
from .recording import BINARY, IMAGE, SENT, TEXT, Writer


def _tls(insecure: bool) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if insecure:                       # plant equipment often carries a certificate no authority signed
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    return ctx


def _pause(until: float):
    while time.monotonic() < until:
        yield None
        time.sleep(min(0.2, max(0.0, until - time.monotonic())))


def _ws(url, send, headers, insecure, **_):
    from websockets.sync.client import connect
    u = urlsplit(url)
    secure = u.scheme == "wss"
    headers = dict(headers)
    asked = [headers.pop(k) for k in list(headers) if k.lower() == "sec-websocket-protocol"]   # negotiated, not just sent
    protocols = [p.strip() for p in ",".join(asked).split(",") if p.strip()] or None
    sock = guard.connect(u.hostname, u.port or (443 if secure else 80))
    with connect(url, sock=sock, ssl=_tls(insecure) if secure else None, additional_headers=headers or None,
                 subprotocols=protocols, max_size=None, proxy=None) as ws:
        for text in send:
            ws.send(text)
            yield SENT, text.encode()
        while True:
            try:
                msg = ws.recv(timeout=1)
            except TimeoutError:
                yield None
                continue
            yield (TEXT, msg.encode()) if isinstance(msg, str) else (BINARY, msg)


def _http(url, every, headers, insecure, **_):
    u = urlsplit(url)
    secure = u.scheme == "https"
    while True:
        started = time.monotonic()
        sock = guard.connect(u.hostname, u.port or (443 if secure else 80))
        conn = http.client.HTTPSConnection(u.hostname) if secure else http.client.HTTPConnection(u.hostname)
        conn.sock = _tls(insecure).wrap_socket(sock, server_hostname=u.hostname) if secure else sock
        conn.request("GET", (u.path or "/") + ("?" + u.query if u.query else ""),
                     headers={"Host": u.netloc, "Connection": "close", **dict(headers)})
        reply = conn.getresponse()                             # a redirect is an error, never followed
        body = reply.read()
        conn.close()
        if reply.status != 200:
            raise OSError(f"HTTP {reply.status}")
        text = reply.getheader("Content-Type", "").startswith(("text/", "application/json"))
        yield (TEXT if text else BINARY), body
        yield from _pause(started + every)


def _tcp(url, **_):
    u = urlsplit(url)
    with guard.connect(u.hostname, u.port) as sock:
        sock.settimeout(1)
        while True:
            try:
                data = sock.recv(65536)
            except socket.timeout:
                yield None
                continue
            if not data:
                raise ConnectionError("the far end closed the connection")
            yield BINARY, data


def _udp(url, **_):
    u = urlsplit(url)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((u.hostname or "0.0.0.0", u.port))
        sock.settimeout(1)
        while True:
            try:
                data, peer = sock.recvfrom(65535)
            except socket.timeout:
                yield None
                continue
            if guard.is_plant(peer[0]):
                yield BINARY, data


def _screen(url, every, box, **_):
    import mss
    import mss.tools
    with mss.mss() as grabber:
        region = dict(zip(("left", "top", "width", "height"), box)) if box else grabber.monitors[0]
        while True:
            started = time.monotonic()
            shot = grabber.grab(region)
            yield IMAGE, mss.tools.to_png(shot.rgb, shot.size)
            yield from _pause(started + every)


SOURCES = {"ws": _ws, "wss": _ws, "http": _http, "https": _http, "tcp": _tcp, "udp": _udp, "screen": _screen}


def stream(source: str, seconds: float | None = None, say=say, counts: dict | None = None, **how):
    """Everything a source sends, as (kind, bytes), until `seconds` pass; None whenever it is idle.

    Comes back by itself when the source drops, waiting longer each time. `how` holds the
    source's own options: send, headers, every, box, insecure.
    """
    scheme = urlsplit(source if "://" in source else source + "://").scheme
    if scheme not in SOURCES:
        raise ValueError(f"cannot read {source!r}; expected one of {', '.join(sorted(SOURCES))}")
    how = {"send": (), "headers": (), "every": 1.0, "box": None, "insecure": False, **how}
    deadline = time.monotonic() + seconds if seconds else None
    wait = 1.0
    while True:
        try:
            for item in SOURCES[scheme](source, **how):
                if item:
                    wait = 1.0
                yield item
                if deadline and time.monotonic() >= deadline:
                    return
        except guard.Refused:
            raise
        except Exception as e:                               # a drop, a refusal, a reset: note it and come back
            if deadline and time.monotonic() + wait >= deadline:
                say(f"source lost ({type(e).__name__}: {e}); out of time")
                return
            if counts is not None:
                counts["reconnects"] = counts.get("reconnects", 0) + 1
            say(f"source lost ({type(e).__name__}: {e}); trying again in {wait:.0f} s")
            time.sleep(wait)
            wait = min(wait * 2, 30.0)


def record(source: str, out, seconds: float | None = None, keep_gb: float | None = None, say=say, **how) -> dict:
    """Record until `seconds` pass or Ctrl-C. Returns the totals."""
    u = urlsplit(source if "://" in source else source + "://")
    label = u.scheme + ("://" + u.netloc + u.path if u.netloc else "")       # no query string: it may hold a token
    started = last = time.monotonic()
    counts = {"reconnects": 0}
    with Writer(out, label, keep_gb=keep_gb, **({"box": list(how["box"])} if how.get("box") else {})) as w:
        def totals():
            took = max(time.monotonic() - started, 1e-9)
            return {"frames": w.frames, "bytes": w.bytes, "seconds": round(took, 1), **counts,
                    "kb_per_s": round(w.bytes / took / 1e3, 1), "gb_per_day": round(w.bytes / took * 86400 / 1e9, 2)}
        try:
            for item in stream(source, seconds, say, counts, **how):
                if item:
                    w.write(*item)
                if time.monotonic() - last >= 5:
                    last = time.monotonic()
                    t = totals()
                    say(f"{t['frames']} frames, {t['bytes'] / 1e6:.1f} MB in {t['seconds']:.0f} s: "
                        f"{t['kb_per_s']:.0f} kB a second, {t['gb_per_day']:.1f} GB a day at this rate")
        except KeyboardInterrupt:
            pass
        return totals()
