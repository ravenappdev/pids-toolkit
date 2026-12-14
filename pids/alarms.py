"""Read an alarm list as the plant exports it, whatever it calls its columns.

Handles CSV and Excel, title rows above the header, day-first dates, a "GMT+0530" suffix,
and distances in kilometres or metres. What it understood is reported, so a wrong guess
is seen at once and corrected with a column map.
"""

from __future__ import annotations

import csv
import datetime as dt
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

# What we need, and the names plants give it. Earlier names win.
COLUMNS = {
    "id":       ("alarm id", "alarm no", "event id", "id"),
    "time":     ("alarm time", "event time", "start time", "date time", "datetime", "timestamp", "raised", "time"),
    "position": ("chainage", "distance", "location m", "position m", "km"),
    "channel":  ("fibre line", "fiber line", "fibre", "fiber", "channel", "line"),
    "type":     ("alarm type", "event type", "type", "category"),
    "verdict":  ("classification", "field verification", "verdict", "verification", "result"),
    "activity": ("resolve comment", "resolution", "activity", "cause", "remarks"),
    "threat":   ("threat level", "threat", "severity", "priority"),
    "status":   ("status", "state"),
}
_DATES = ("%d/%m/%Y %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S",
          "%d/%m/%Y %H:%M", "%d-%m-%Y %H:%M", "%Y-%m-%d %H:%M", "%d %b %Y %H:%M:%S", "%d-%b-%Y %H:%M:%S")
_ZONE = re.compile(r"\s*(?:GMT|UTC)?\s*([+-])(\d{2}):?(\d{2})$|\s*(Z|UTC|GMT)$", re.I)


@dataclass
class Alarm:
    id: str
    t: float                 # seconds since 1970, UTC
    pos_m: float
    channel: int
    type: str = ""
    verdict: str = ""        # genuine, nuisance, false, or "" when nobody has said
    activity: str = ""
    raw: dict = field(default_factory=dict, repr=False)


def _plain(name) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(name).lower()).strip()


def match_columns(header: list, given: dict | None = None) -> dict:
    """Which of the file's columns is which. `given` (ours -> theirs) overrides the guess."""
    plain = {h: _plain(h) for h in header if h not in (None, "")}
    found = dict(given or {})
    for ours, names in COLUMNS.items():
        if ours in found:
            continue
        free = {h: p for h, p in plain.items() if h not in found.values()}
        for name in names:
            hit = next((h for h, p in free.items() if re.search(rf"\b{name}\b", p)), None)
            if hit:
                found[ours] = hit
                break
    return found


def parse_time(value, zone: dt.timezone, month_first: bool = False) -> float:
    if isinstance(value, dt.datetime):
        return (value if value.tzinfo else value.replace(tzinfo=zone)).timestamp()
    text = str(value).strip()
    m = _ZONE.search(text)
    if m:
        text = text[:m.start()]
        if m.group(1):
            sign = -1 if m.group(1) == "-" else 1
            zone = dt.timezone(sign * dt.timedelta(hours=int(m.group(2)), minutes=int(m.group(3))))
        else:
            zone = dt.timezone.utc
    text = re.sub(r"\.\d+$", "", text.replace("T", " ").strip())
    for fmt in _DATES:
        if month_first:
            fmt = fmt.replace("%d/%m", "%m/%d").replace("%d-%m", "%m-%d")
        try:
            return dt.datetime.strptime(text, fmt).replace(tzinfo=zone).timestamp()
        except ValueError:
            pass
    raise ValueError(f"cannot read the time {value!r}")


def verdict_of(text) -> str:
    t = _plain(text or "")
    for word, verdict in (("nuisance", "nuisance"), ("false", "false"), ("genuine", "genuine"),
                          ("real", "genuine"), ("intrusion", "genuine"), ("threat", "genuine")):
        if word in t.split():
            return verdict
    return ""


def _rows(path: Path) -> list[list]:
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        import openpyxl
        sheet = openpyxl.load_workbook(path, read_only=True, data_only=True).worksheets[0]
        return [list(r) for r in sheet.iter_rows(values_only=True)]
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
        sample = f.read(8192)
        f.seek(0)
        delimiter = max(",;\t|", key=sample.count)
        return list(csv.reader(f, delimiter=delimiter))


class Reader:
    """Turns one row, or one live alarm message, into an Alarm."""

    def __init__(self, header: list, zone_hours: float = 5.5, unit: str = "auto", columns: dict | None = None,
                 month_first: bool = False):
        self.columns = match_columns(header, columns)
        self.usable = "time" in self.columns and "position" in self.columns
        self.zone = dt.timezone(dt.timedelta(hours=zone_hours))
        self.month_first = month_first
        named_km = self.usable and "km" in _plain(self.columns["position"]).split()
        self.unit = "km" if unit == "km" or (unit == "auto" and named_km) else "m"

    def __call__(self, record: dict) -> Alarm:
        """Raises ValueError when the time or the place is missing or unreadable."""
        get = lambda ours: record.get(self.columns[ours]) if ours in self.columns else None
        numbers = re.findall(r"-?\d+(?:\.\d+)?", str(get("position") or ""))
        if get("time") in (None, "") or not numbers:
            raise ValueError("no time or no position")
        digits = re.findall(r"\d+", str(get("channel") or ""))
        return Alarm(id=str(get("id") or ""), t=parse_time(get("time"), self.zone, self.month_first),
                     pos_m=float(numbers[0]) * (1000.0 if self.unit == "km" else 1.0),
                     channel=int(digits[-1]) if digits else 0, type=str(get("type") or ""),
                     verdict=verdict_of(get("verdict")), activity=str(get("activity") or "").strip(), raw=dict(record))


def load(path, **how) -> tuple[list[Alarm], dict]:
    """The file's alarms in time order, and a note of how the file was read. `how` as for Reader."""
    rows = _rows(Path(path))
    # The header is the row, among the first thirty, that names the most columns we know.
    head = max(range(min(30, len(rows))), key=lambda i: len(match_columns(rows[i])), default=0)
    reader = Reader(rows[head], **how)
    if not reader.usable:
        raise ValueError(f"no time and position columns found in {path}; pass a column map. Header read as: {rows[head]}")
    alarms, skipped = [], 0
    for row in rows[head + 1:]:
        try:
            alarms.append(reader(dict(zip(rows[head], row))))
        except ValueError:
            skipped += 1
    alarms.sort(key=lambda a: a.t)
    return alarms, {"header_row": head + 1, "columns": reader.columns, "rows": len(alarms), "skipped": skipped,
                    "position_unit": reader.unit}


def summary(alarms: list[Alarm], info: dict) -> list[str]:
    """A plain-text profile: what was read, and how the alarms fall by verdict, type, hour and place."""
    out = [f"{info['rows']} alarms read, {info['skipped']} rows skipped; header on row {info['header_row']}; "
           f"positions in {info['position_unit']}", "Columns: " + ", ".join(f"{k} = {v!r}" for k, v in info["columns"].items())]
    if not alarms:
        return out
    stamp = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    out.append(f"From {stamp(alarms[0].t)} to {stamp(alarms[-1].t)}")

    def table(title, values, top=12):
        counts = Counter(values).most_common(top)
        out.extend(["", title] + [f"  {n:6d}  {100 * n / len(alarms):5.1f}%  {k}" for k, n in counts])

    table("By verdict", (a.verdict or "(none given)" for a in alarms))
    table("By the PIDS's own type", (a.type or "(blank)" for a in alarms))
    table("By activity found", (a.activity or "(blank)" for a in alarms))
    table("By channel", (f"channel {a.channel}" for a in alarms))
    table("Busiest kilometres", (f"channel {a.channel}, km {int(a.pos_m // 1000)}" for a in alarms))
    hours = Counter(dt.datetime.fromtimestamp(a.t, dt.timezone.utc).hour for a in alarms)
    out += ["", "By hour (UTC): " + " ".join(f"{h:02d}:{hours.get(h, 0)}" for h in range(24))]
    return out


def save(alarms: list[Alarm], path) -> None:
    """The alarms in one fixed shape, whatever the export looked like."""
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["id", "time_utc", "time_unix", "channel", "pos_m", "type", "verdict", "activity"])
        for a in alarms:
            w.writerow([a.id, dt.datetime.fromtimestamp(a.t, dt.timezone.utc).isoformat(), f"{a.t:.3f}", a.channel,
                        f"{a.pos_m:.1f}", a.type, a.verdict, a.activity])
