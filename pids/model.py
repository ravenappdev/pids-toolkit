"""The first model: is this alarm a genuine intrusion or a nuisance, and what activity is it?

Built to the one rule that matters: a genuine dig is never waved through. The line between
the two answers is set from the genuine alarms the model was least sure of, then halved,
and anything the model cannot judge is passed on as genuine: a clip with its signal
missing, and one with nothing above the noise at the alarm's place (the PIDS saw
something there; if we do not, our place or clock is wrong, not the alarm).
"""

from __future__ import annotations

import csv
import json
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import __version__
from .features import NAMES, describe, features

SAFETY = 0.5      # the line sits at this share of the lowest score any genuine alarm got
MIN_LINES = 0.5   # a clip with fewer than this share of its lines is "signal missing"
IST = 19800.0     # seconds ahead of UTC: a day, for testing day by day, is an Indian day


@dataclass
class Verdict:
    label: str            # genuine, unsure (kept: treat as genuine) or nuisance
    activity: str         # the model's best name for it, "" if it was never taught any
    genuine: float        # how likely a genuine intrusion, 0 to 1
    reason: str


def _forest():
    from sklearn.ensemble import RandomForestClassifier
    return RandomForestClassifier(n_estimators=200, min_samples_leaf=2, class_weight="balanced", random_state=0, n_jobs=1)


def _held_out(X, y, groups):
    """Each alarm scored by a model that never saw it, nor (given three days or more) its day."""
    from sklearn.model_selection import GroupKFold, StratifiedKFold, cross_val_predict
    days = np.unique(groups)
    if len(days) >= 3 and all(len(np.unique(y[groups == d])) > 1 for d in days):
        how, name = GroupKFold(min(5, len(days))), f"day by day over {len(days)} days"
    else:
        folds = min(5, int(np.bincount(y).min()))
        how, name = StratifiedKFold(folds, shuffle=True, random_state=0), f"{folds} mixed folds (under three full days of data)"
    grouped = {"groups": groups} if isinstance(how, GroupKFold) else {}
    return cross_val_predict(_forest(), X, y, cv=how, method="predict_proba", **grouped), name


def train(match_dir, out) -> tuple[dict, list[str]]:
    """Train from a `match` folder's clips and verdicts. Returns the model and a plain report."""
    import joblib
    match_dir = Path(match_dir)
    with open(match_dir / "matches.csv", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    cut = json.loads((match_dir / "match.json").read_text())
    X = np.array([features(_clip(match_dir, r), float(r["rate"]), float(r["bin_m"])) for r in rows])
    heard = X[:, 0] > 0                                       # silent clips are kept by rule, never scored
    told = np.array([r["verdict"] in ("genuine", "nuisance", "false") for r in rows]) & heard
    y = np.array([r["verdict"] == "genuine" for r in rows], int)[told]
    days = np.array([int((float(r["time_unix"]) + IST) // 86400) for r in rows])[told]
    if y.sum() < 2 or (1 - y).sum() < 2:
        raise ValueError(f"need at least two genuine and two other alarms with a verdict; have {y.sum()} and {(1 - y).sum()}")

    score, how = _held_out(X[told], y, days)
    line = SAFETY * score[y == 1, 1].min()
    removed = float((score[y == 0, 1] < line).mean())
    report = [f"{len(rows)} clips, {told.sum()} with a verdict and a signal: {y.sum()} genuine, {(1 - y).sum()} nuisance or false",
              f"{(~heard).sum()} clips show nothing above the noise at the alarm's place: always kept, left out of training."
              + (" Many: check --clock-offset and the distance fit." if (~heard).mean() > 0.2 else ""),
              f"Tested {how}.", "",
              f"Line set at {line:.3f}: no genuine alarm scored below {score[y == 1, 1].min():.3f}, and the line is {SAFETY:.0%} of that.",
              "Below the line an alarm is called nuisance; from the line to 0.50 it is \"unsure\" and kept.",
              f"  genuine alarms missed at this line:  0 of {y.sum()}",
              f"  nuisance alarms removed:             {removed:.0%} ({int((score[y == 0, 1] < line).sum())} of {(1 - y).sum()})",
              f"At the usual 0.50 line instead:        {int((score[y == 1, 1] < 0.5).sum())} genuine missed, "
              f"{(score[y == 0, 1] < 0.5).mean():.0%} nuisance removed"]
    model = {"version": __version__, "names": NAMES, "line": float(line), "scale": cut["scale"],
             "clip": {k: cut[k] for k in ("before_s", "after_s", "half_m")},
             "binary": _forest().fit(X[told], y), "activity": None}

    # What activity: only names seen often enough to test.
    names = np.array([r["activity"] if h else "" for r, h in zip(rows, heard)])
    common = [n for n in np.unique(names[names != ""]) if (names == n).sum() >= 5]
    known = np.isin(names, common)
    if len(common) >= 2:
        labels = np.searchsorted(common, names[known])
        guess, _ = _held_out(X[known], labels, np.zeros(known.sum()))
        hit = guess.argmax(axis=1) == labels
        report += ["", f"Activity named correctly: {hit.mean():.0%} of {known.sum()} clips, {len(common)} activities"]
        report += [f"  {n:24s} {hit[labels == i].mean():4.0%} of {(labels == i).sum()}" for i, n in enumerate(common)]
        model["activity"], model["activities"] = _forest().fit(X[known], labels), common

    took = []
    for r in rows[:100]:
        z = _clip(match_dir, r)
        t = time.perf_counter()
        judge(model, z, float(r["rate"]), float(r["bin_m"]))
        took.append((time.perf_counter() - t) * 1000)
    report += ["", f"Time per verdict on this machine: median {np.median(took):.0f} ms, slowest {max(took):.0f} ms (target 1000)",
               "", "Which features decide (share of the forest's splits):"]
    report += [f"  {n:16s} {w:.2f}" for w, n in sorted(zip(model["binary"].feature_importances_, NAMES), reverse=True)]
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    joblib.dump(model, out / "model.joblib")
    (out / "train_report.txt").write_text("\n".join(report) + "\n")
    with open(out / "features.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["alarm_id", "verdict", "activity", *NAMES])
        w.writerows([r["alarm_id"], r["verdict"], r["activity"], *(f"{v:.4g}" for v in x)] for r, x in zip(rows, X))
    return model, report


def _clip(match_dir: Path, row: dict) -> np.ndarray:
    return np.load(match_dir / row["clip"]).astype(np.float32)


def load(path) -> dict:
    import joblib
    return joblib.load(path)


def judge(model: dict, z: np.ndarray, rate: float, bin_m: float) -> Verdict:
    """One verdict from one clip (`bin_m` its metres per bin). When in doubt, genuine: a real alarm is never silenced."""
    expected = (model["clip"]["before_s"] + model["clip"]["after_s"]) * rate
    if len(z) < MIN_LINES * expected or not np.isfinite(z).all():
        return Verdict("unsure", "", 1.0, "signal missing or unreadable around the alarm; kept")
    f = features(z, rate, bin_m)
    if f[0] == 0:
        return Verdict("unsure", "", 1.0, "nothing above the noise at the alarm's place; kept")
    p = float(model["binary"].predict_proba(f[None])[0, 1])
    activity = ""
    if model["activity"] is not None:
        activity = str(model["activities"][int(model["activity"].predict(f[None])[0])])
    label = "genuine" if p >= 0.5 else "unsure" if p >= model["line"] else "nuisance"
    return Verdict(label, activity, p, describe(f))
