"""Record a source exactly as it arrives, understanding none of it.

    ws://host/path     a WebSocket, as the waterfall page opens it (wss:// too)
    http://host/path   an address fetched over and over, for a page that polls (https:// too)
    tcp://host:port    a plain byte stream
    udp://:port        datagrams sent or broadcast to this desktop

Read-only: it sends nothing but the messages the page itself sends to subscribe (`send`).
"""

from __future__ import annotations

import http.client
import socket
import ssl
import time
from urllib.parse import urlsplit, urlunsplit

from . import guard, say
from .recording import BINARY, SENT, TEXT, Writer


def _tls(insecure: bool, old: bool = False) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if insecure:                       # plant equipment often carries a certificate no authority signed
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    if old:                            # and older TLS than Python's defaults allow, which a browser may still accept
        ctx.minimum_version = ssl.TLSVersion.TLSv1
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
        ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
    return ctx


def _pause(until: float):
    while time.monotonic() < until:
        yield None
        time.sleep(min(0.2, max(0.0, until - time.monotonic())))


_ROUTES: dict[str, tuple[str, bool]] = {}      # address as given -> (scheme, old TLS) that answered


def _open_ws(url: str, headers: dict, protocols, insecure: bool):
    """A WebSocket to `url`, however the far end speaks: the scheme given, else the other one, else old TLS.

    "wss" on a plain port fails as "EOF occurred in violation of protocol", "ws" on a TLS port as "no valid
    HTTP response", and an old server refuses Python's newer TLS. Same host and port every time; what
    answers is remembered for reconnects. An HTTP answer (401, 403, 404) means the route is right and the
    request is not, so it is not tried another way.
    """
    from websockets.exceptions import InvalidStatus
    from websockets.sync.client import connect
    u = urlsplit(url)
    port = u.port or (443 if u.scheme == "wss" else 80)
    other = "ws" if u.scheme == "wss" else "wss"
    routes = [_ROUTES[url]] if url in _ROUTES else [(u.scheme, False), (other, False), ("wss", True)]
    failed = []
    for scheme, old in routes:
        target = urlunsplit((scheme, f"{u.hostname}:{port}", u.path, u.query, ""))
        sock = guard.connect(u.hostname, port)
        try:
            ws = connect(target, sock=sock, ssl=_tls(insecure, old) if scheme == "wss" else None, open_timeout=10, close_timeout=2,
                         additional_headers=headers or None, subprotocols=protocols, max_size=None, proxy=None)
        except InvalidStatus as e:
            sock.close()
            raise ConnectionError(f"{target} answered HTTP {e.response.status_code}. {_hint(e.response.status_code)}") from None
        except Exception as e:                          # noqa: BLE001  each way that fails is reported below
            sock.close()
            failed.append(f"{target}{' with old TLS' if old else ''}: {type(e).__name__}: {e}")
            continue
        if url not in _ROUTES:
            _ROUTES[url] = scheme, old
            if (scheme, old) != (u.scheme, False):
                say(f"connected as {target}{' with old TLS (TLS 1.0+, any cipher)' if old else ''}; "
                    f"{url} as given did not answer")
        return ws
    hint = ("The certificate is not signed by an authority this desktop knows: run again with --insecure."
            if any("CERTIFICATE_VERIFY_FAILED" in f for f in failed) else
            f"Check the address in DevTools, and that this desktop may reach it: pids doctor --reach {u.hostname}:{port}")
    raise ConnectionError("no way in. " + " | ".join(failed) + ". " + hint)


def _hint(status: int) -> str:
    if status in (401, 403):
        return ("The server wants what the page sends: in DevTools, Network, the WebSocket row, Headers, copy the "
                'Cookie, Authorization or Origin header and add each as --header "Name: value"')
    if status == 404:
        return "Nothing at this path: copy the address exactly from DevTools"
    return ('The server wants something the page sends: a subprotocol (--header "Sec-WebSocket-Protocol: ...") '
            "or another header, both in DevTools under the WebSocket row's Headers")


def _ws(url, send, headers, insecure, **_):
    headers = dict(headers)
    asked = [headers.pop(k) for k in list(headers) if k.lower() == "sec-websocket-protocol"]   # negotiated, not just sent
    protocols = [p.strip() for p in ",".join(asked).split(",") if p.strip()] or None
    with _open_ws(url, headers, protocols, insecure) as ws:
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


SOURCES = {"ws": _ws, "wss": _ws, "http": _http, "https": _http, "tcp": _tcp, "udp": _udp}


def stream(source: str, seconds: float | None = None, say=say, counts: dict | None = None, **how):
    """Everything a source sends, as (kind, bytes), until `seconds` pass; None whenever it is idle.

    Comes back by itself when the source drops, waiting longer each time. `how` holds the
    source's own options: send, headers, every, insecure.
    """
    scheme = urlsplit(source if "://" in source else source + "://").scheme
    if scheme not in SOURCES:
        raise ValueError(f"cannot read {source!r}; expected one of {', '.join(sorted(SOURCES))}")
    how = {"send": (), "headers": (), "every": 1.0, "insecure": False, **how}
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
    with Writer(out, label, keep_gb=keep_gb) as w:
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
