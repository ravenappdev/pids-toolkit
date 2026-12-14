#!/usr/bin/env python3
"""End-to-end check of the POC desktop's stack against the stand-in controller.

A STAND-IN for the toolkit's own commands, which this repository does not hold yet: it walks
the same road (record raw, decode, line up with alarms, features, model, timing) with the
same pinned libraries, so what it proves is the machine and the stack, not the toolkit's code.
Every figure it prints about detection comes from made-up signal.
"""
import argparse, asyncio, io, json, os, platform, socket, struct, sys, time, traceback, urllib.request

RESULTS = []


def step(name):
    def wrap(fn):
        def run(*a, **k):
            t = time.time()
            try:
                detail = fn(*a, **k)
                status = "PASS"
                if isinstance(detail, tuple):
                    status, detail = detail
            except Exception as e:  # a failed step must not hide the ones after it
                status, detail = "FAIL", "%s: %s | %s" % (type(e).__name__, e, traceback.format_exc(limit=2).replace("\n", " / "))
            RESULTS.append({"step": name, "status": status, "seconds": round(time.time() - t, 2), "detail": detail})
            print("[%s] %s: %s" % (status, name, detail), flush=True)
            return status == "PASS"
        return run
    return wrap


@step("machine")
def machine():
    import shutil
    d = {"os": platform.platform(), "python": sys.version.split()[0], "cpus": os.cpu_count(),
         "user": os.environ.get("USERNAME") or os.environ.get("USER"), "disk_free_gb": round(shutil.disk_usage(".").free / 1e9, 1)}
    try:
        import ctypes
        class M(ctypes.Structure):
            _fields_ = [("l", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [(n, ctypes.c_ulonglong) for n in "tp ap tpf apf tv av aev".split()]
        m = M(); m.l = ctypes.sizeof(M); ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        d["ram_gb"] = round(m.tp / 1e9, 1)
        d["admin"] = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        pass
    return json.dumps(d)


@step("no internet")
def offline():
    reached = []
    for host, port in (("1.1.1.1", 443), ("8.8.8.8", 53), ("pypi.org", 443), ("151.101.0.223", 443)):
        try:
            socket.create_connection((host, port), timeout=4).close()
            reached.append("%s:%d" % (host, port))
        except OSError:
            pass
    return ("FAIL", "reached " + ", ".join(reached)) if reached else "4 public addresses tried, none reachable"


@step("libraries import")
def imports(optional):
    import importlib
    mods = ["numpy", "scipy.signal", "pandas", "sklearn.ensemble", "joblib", "matplotlib", "PIL", "openpyxl", "xlrd",
            "websockets", "mss", "onnxruntime", "google.protobuf", "flatbuffers", "sympy", "dateutil", "pytz", "tzdata",
            "contourpy", "cycler", "fontTools", "kiwisolver", "pyparsing", "packaging", "threadpoolctl", "mpmath",
            "humanfriendly", "coloredlogs", "et_xmlfile"]
    if sys.platform == "win32":
        mods.append("pyreadline3")
    if optional:
        mods += ["onnx", "skl2onnx", "psycopg", "typing_extensions"]
    bad = []
    for m in mods:
        try:
            importlib.import_module(m)
        except Exception as e:
            bad.append("%s (%s: %s)" % (m, type(e).__name__, str(e)[:120]))
    return ("FAIL", "; ".join(bad)) if bad else "%d modules" % len(mods)


def http_get(url):
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return op.open(url, timeout=15).read()


@step("controller page and truth")
def page(base, out):
    html = http_get(base + "/")
    truth = json.loads(http_get(base + "/truth.json"))
    json.dump(truth, open(os.path.join(out, "truth.json"), "w"))
    return "page %d bytes, WebSocket in page: %s, %d events on the timetable" % (len(html), b"WebSocket" in html, len(truth["events"]))


REC = struct.Struct("<dBI")  # receive time, 0 binary / 1 text, length


@step("record raw stream")
def record(ws_url, out, seconds):
    from websockets.asyncio.client import connect
    path = os.path.join(out, "stream.raw")
    stats = {"frames": 0, "bytes": 0, "text": 0, "gaps": 0}

    async def go():
        last = {}
        async with connect(ws_url, max_size=None, compression=None, proxy=None) as ws:
            await ws.send(json.dumps({"action": "subscribe", "stream": "waterfall", "channels": [1, 2]}))
            await ws.send(json.dumps({"action": "subscribe", "stream": "alarms"}))
            end = time.time() + seconds
            with open(path, "wb") as f:
                while time.time() < end:
                    msg = await asyncio.wait_for(ws.recv(), 20)
                    now = time.time()
                    if isinstance(msg, str):
                        stats["text"] += 1
                        data, kind = msg.encode(), 1
                    else:
                        data, kind = msg, 0
                        ch, seq = struct.unpack_from("<HI", data, 6)
                        if ch in last and seq != last[ch] + 1:
                            stats["gaps"] += 1
                        last[ch] = seq
                        stats["frames"] += 1
                    f.write(REC.pack(now, kind, len(data)) + data)
                    stats["bytes"] += len(data)
    asyncio.run(go())
    rate = stats["bytes"] / seconds
    stats.update(seconds=seconds, kb_per_s=round(rate / 1e3, 1), gb_per_day=round(rate * 86400 / 1e9, 1),
                 file_mb=round(os.path.getsize(path) / 1e6, 1))
    json.dump(stats, open(os.path.join(out, "record_stats.json"), "w"))
    return ("FAIL" if stats["gaps"] or not stats["frames"] else "PASS"), json.dumps(stats)


def load(out):
    import numpy as np
    hdr = struct.Struct("<4sHHIdIIf")
    lines, times, texts = {}, {}, []
    with open(os.path.join(out, "stream.raw"), "rb") as f:
        while True:
            h = f.read(REC.size)
            if len(h) < REC.size:
                break
            rx, kind, n = REC.unpack(h)
            data = f.read(n)
            if kind == 1:
                texts.append(json.loads(data))
                continue
            magic, ver, ch, seq, t, start, bins, bin_m = hdr.unpack_from(data)
            lines.setdefault(ch, []).append(np.frombuffer(data, "<u2", bins, hdr.size))
            times.setdefault(ch, []).append(t)
    wf = {ch: np.vstack(v) for ch, v in lines.items()}
    tm = {ch: np.array(v) for ch, v in times.items()}
    return wf, tm, texts


@step("decode to waterfall")
def decode(out, state):
    import numpy as np
    wf, tm, texts = load(out)
    state.update(wf=wf, tm=tm, texts=texts)
    for ch in wf:
        np.savez_compressed(os.path.join(out, "wf-ch%d.npz" % ch), wf=wf[ch], t=tm[ch])
    shape = {ch: list(a.shape) for ch, a in wf.items()}
    dt = {ch: round(float(np.median(np.diff(t))), 3) for ch, t in tm.items()}
    return "channels %s, line spacing s %s, %d health and %d alarm messages" % (
        shape, dt, sum(t.get("type") == "health" for t in texts), sum(t.get("type") == "alarm" for t in texts))


@step("waterfall picture")
def picture(out, state):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np
    wf, tm = state["wf"][1], state["tm"][1]
    k = wf.shape[1] // 1600
    small = wf[:, : k * 1600].reshape(wf.shape[0], 1600, k).max(axis=2)
    fig, ax = plt.subplots(figsize=(14, 7), dpi=110)
    ax.imshow(np.log10(small + 1.0), aspect="auto", cmap="turbo", vmin=2.4, vmax=4.0,
              extent=[0, wf.shape[1] * 5 / 1000, (tm[-1] - tm[0]) / 60, 0])
    ax.set_xlabel("distance along the fibre, km"); ax.set_ylabel("minutes since recording began")
    ax.set_title("Channel 1 as recorded on the test desktop (synthetic signal)")
    p = os.path.join(out, "waterfall_ch1.png")
    fig.savefig(p, bbox_inches="tight")
    from PIL import Image
    return "%s %s" % (os.path.basename(p), Image.open(p).size)


@step("alarm export reads")
def alarms(base, out, state):
    import pandas as pd
    raw = http_get(base + "/export/alarms.csv").decode("utf-8")
    open(os.path.join(out, "alarms_export.csv"), "w", newline="").write(raw)
    rows = raw.splitlines()
    head = next(i for i, r in enumerate(rows) if r.startswith("Alarm ID"))
    df = pd.read_csv(io.StringIO(raw), skiprows=head)
    when = pd.to_datetime(df["Alarm Time"].str.replace(" GMT+0530", "+05:30", regex=False), format="%d/%m/%Y %H:%M:%S%z")
    df["epoch"] = when.astype("int64") / 1e9 if str(when.dtype).endswith("ns, UTC+05:30]") else when.map(lambda x: x.timestamp())
    df["channel"] = df["Fibre Line"].str.extract(r"CH(\d+)").astype(int)
    df["pos_m"] = df["Chainage (km)"].astype(float) * 1000
    state["alarms"] = df
    df.to_excel(os.path.join(out, "alarms_normalized.xlsx"), index=False)
    back = pd.read_excel(os.path.join(out, "alarms_normalized.xlsx"))
    return "%d alarms, %d columns, header on row %d, by verdict %s, Excel round trip %d rows" % (
        len(df), df.shape[1], head + 1, df["Classification"].fillna("Unclassified").value_counts().to_dict(), len(back))


def features_of(clip, rate, bin_m):
    import numpy as np
    e_t = clip.sum(axis=1)                      # energy per line
    e_x = clip.sum(axis=0)                      # energy per distance bin
    tot = float(clip.sum()) + 1e-9
    on = e_t > 0.2 * e_t.max() if e_t.max() > 0 else e_t > 1
    x = np.arange(clip.shape[1])
    cen = (clip * x).sum(axis=1) / (clip.sum(axis=1) + 1e-9)
    slope = float(np.polyfit(np.flatnonzero(on), cen[on], 1)[0]) * bin_m * rate if on.sum() > 5 else 0.0
    z = e_t - e_t.mean()
    ac = np.correlate(z, z, "full")[len(z) - 1:]
    ac = ac / (ac[0] + 1e-9)
    width = float((e_x > 0.2 * e_x.max()).sum()) * bin_m if e_x.max() > 0 else 0.0
    kurt = float(((z / (z.std() + 1e-9)) ** 4).mean())
    return [np.log10(tot), float(np.log10(clip.max() + 1)), width, float(on.mean()), abs(slope), kurt,
            float(ac[2:40].max()) if len(ac) > 40 else 0.0, float(on.sum()) / rate]


FEATURES = ["log_energy", "log_peak", "width_m", "duty", "speed_m_s", "kurtosis", "periodicity", "active_s"]


def cut(state, ch, t, pos, bin_m, before=45.0, after=75.0, half_m=500.0):
    import numpy as np
    wf, tm = state["wf"][ch], state["tm"][ch]
    if t - before < tm[0] or t + after > tm[-1]:
        return None
    i0, i1 = np.searchsorted(tm, [t - before, t + after])
    b = int(pos / bin_m); h = int(half_m / bin_m)
    b0, b1 = max(0, b - h), min(wf.shape[1], b + h)
    c = wf[i0:i1, b0:b1].astype(np.float32) - state["floor"][ch][b0:b1]
    return np.clip(c - 3 * state["noise"][ch][b0:b1], 0, None)


@step("match alarms, features, model")
def model(out, state, truth):
    import numpy as np
    import pandas as pd
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.model_selection import StratifiedKFold, cross_val_predict
    bin_m, rate = truth["bin_m"], truth["rate_hz"]
    state["floor"] = {ch: np.median(w[::7], axis=0).astype(np.float32) for ch, w in state["wf"].items()}
    # Spread from the median's own deviation: a spot that is busy a third of the time (a rail
    # crossing) must not have its trains counted as noise.
    state["noise"] = {ch: (1.4826 * np.median(np.abs(w[::7] - state["floor"][ch]), axis=0)).astype(np.float32) for ch, w in state["wf"].items()}
    df = state["alarms"]
    rows, used = [], []
    for _, a in df.iterrows():
        c = cut(state, int(a["channel"]), a["epoch"], a["pos_m"], bin_m)
        if c is not None:
            rows.append(features_of(c, rate, bin_m)); used.append(a)
    if not rows:
        return "FAIL", "no alarm fell wholly inside the recording; record for longer than two minutes"
    feats = pd.DataFrame(rows, columns=FEATURES)
    meta = pd.DataFrame(used).reset_index(drop=True)
    feats.assign(alarm_id=meta["Alarm ID"], verdict=meta["Classification"], activity=meta["Resolve Comment"]).to_csv(
        os.path.join(out, "features.csv"), index=False)
    lab = meta["Classification"].isin(["Genuine", "Nuisance"])
    X, y = feats[lab].to_numpy(), (meta.loc[lab, "Classification"] == "Genuine").to_numpy().astype(int)
    if y.sum() < 5 or (1 - y).sum() < 5:
        return "FAIL", "too few labelled clips: %d genuine, %d nuisance" % (y.sum(), (1 - y).sum())
    rf = RandomForestClassifier(n_estimators=200, random_state=0, class_weight="balanced")
    p = cross_val_predict(rf, X, y, cv=StratifiedKFold(5, shuffle=True, random_state=0), method="predict_proba")[:, 1]
    thr = p[y == 1].min()                      # the setting that misses no genuine alarm
    kept = float((p[y == 0] >= thr).mean())
    rf.fit(X, y)
    import joblib
    joblib.dump(rf, os.path.join(out, "baseline_model.joblib"))
    state.update(rf=rf, X=X, meta=meta[lab].reset_index(drop=True))
    return ("%d of %d alarms fell inside the recording; %d genuine, %d nuisance; at zero missed genuine, "
            "%.0f%% of nuisance alarms are removed (synthetic signal, so this proves the plumbing only)" % (
                len(meta), len(df), y.sum(), (1 - y).sum(), 100 * (1 - kept)))


@step("time per decision")
def timing(state, truth):
    import numpy as np
    bin_m, rate, rf, meta = truth["bin_m"], truth["rate_hz"], state["rf"], state["meta"]
    rf.set_params(n_jobs=1)
    ms = []
    for i in range(min(150, len(meta) * 3)):
        a = meta.iloc[i % len(meta)]
        t = time.perf_counter()
        c = cut(state, int(a["channel"]), a["epoch"], a["pos_m"], bin_m)
        rf.predict_proba(np.array([features_of(c, rate, bin_m)]))
        ms.append((time.perf_counter() - t) * 1000)
    ms = np.array(ms)
    worst = float(ms.max())
    return ("PASS" if worst < 1000 else "FAIL"), "clip + features + model: median %.1f ms, p95 %.1f ms, worst %.1f ms over %d decisions (target 1000, stretch 500)" % (
        np.median(ms), np.percentile(ms, 95), worst, len(ms))


@step("ONNX export and runtime")
def onnx_run(out, state):
    import numpy as np
    import onnxruntime as ort
    from skl2onnx import to_onnx
    X = state["X"].astype(np.float32)
    m = to_onnx(state["rf"], X[:1], options={"zipmap": False})
    p = os.path.join(out, "baseline_model.onnx")
    open(p, "wb").write(m.SerializeToString())
    s = ort.InferenceSession(p, providers=["CPUExecutionProvider"])
    name = s.get_inputs()[0].name
    prob = s.run(None, {name: X})[1][:, 1]
    diff = float(np.abs(prob - state["rf"].predict_proba(state["X"])[:, 1]).max())
    t = time.perf_counter()
    for i in range(300):
        s.run(None, {name: X[i % len(X)][None]})
    per = (time.perf_counter() - t) / 300 * 1000
    return ("PASS" if diff < 1e-3 else "FAIL"), "onnxruntime %s, largest difference from scikit-learn %.2g, %.2f ms per decision" % (ort.__version__, diff, per)


@step("screen capture")
def screen(out):
    import mss
    with mss.mss() as s:
        shot = s.grab(s.monitors[0])
        import mss.tools
        mss.tools.to_png(shot.rgb, shot.size, output=os.path.join(out, "screen.png"))
    return "captured %dx%d" % shot.size


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--controller", required=True, help="host:port of the controller")
    ap.add_argument("--out", required=True)
    ap.add_argument("--seconds", type=int, default=1200)
    ap.add_argument("--optional", action="store_true", help="the optional set is installed too")
    ap.add_argument("--expect-internet", action="store_true")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    base, state = "http://" + a.controller, {}
    machine()
    if not a.expect_internet:
        offline()
    imports(a.optional)
    if page(base, a.out) and record("ws://" + a.controller + "/ws", a.out, a.seconds) and decode(a.out, state):
        truth = json.load(open(os.path.join(a.out, "truth.json")))
        picture(a.out, state)
        if alarms(base, a.out, state) and model(a.out, state, truth):
            timing(state, truth)
            if a.optional:
                onnx_run(a.out, state)
    screen(a.out)
    json.dump(RESULTS, open(os.path.join(a.out, "e2e_report.json"), "w"), indent=1)
    bad = [r["step"] for r in RESULTS if r["status"] != "PASS"]
    print("RESULT: %d of %d steps passed%s" % (len(RESULTS) - len(bad), len(RESULTS), "; failed: " + ", ".join(bad) if bad else ""))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
