"""What this desktop is, in one page: the facts the build depends on.

Reads the machine only. It opens no connection unless given a plant address to reach, and
it never tests for the internet: an attempt to leave the plant network is itself the thing
the desktop must not do.
"""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import socket
import sys
import time
from pathlib import Path

from . import __version__, guard

MANIFEST = "MANIFEST.sha256"


def _windows() -> dict:
    """Facts only Windows can give; empty elsewhere."""
    if sys.platform != "win32":
        return {}
    import ctypes
    import winreg
    out = {}

    class Memory(ctypes.Structure):
        _fields_ = [("size", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
            (n, ctypes.c_ulonglong) for n in ("total", "free", "tp", "ap", "tv", "av", "ev")]
    m = Memory()
    m.size = ctypes.sizeof(Memory)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    out["memory"] = f"{m.total / 2 ** 30:.1f} GB, {m.free / 2 ** 30:.1f} GB free"
    out["administrator"] = "yes" if ctypes.windll.shell32.IsUserAnAdmin() else "no"
    try:                                                      # as a screen recording sees it: real pixels, whatever the scaling
        import mss
        with mss.mss() as grabber:
            out["screen"] = "; ".join(f"{m['width']} x {m['height']} at {m['left']},{m['top']}" for m in grabber.monitors[1:])
    except Exception as e:
        out["screen"] = f"not readable ({type(e).__name__})"

    def reg(root, key, name=None):
        try:
            with winreg.OpenKey(root, key) as k:
                return winreg.QueryValueEx(k, name)[0] if name is not None else True
        except OSError:
            return None
    HKLM, HKCR = winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CLASSES_ROOT
    out["processor"] = reg(HKLM, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString") or "?"
    out["windows"] = "{} build {}".format(reg(HKLM, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion", "ProductName"),
                                          reg(HKLM, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion", "CurrentBuild"))
    out["excel"] = "installed" if reg(HKCR, r"Excel.Application") else "not found"
    out["edge"] = reg(HKLM, r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{56EB18F8-B008-4CBD-B6D2-8C97FE7E9062}",
                      "pv") or "not found"
    out["postgresql"] = "installed" if reg(HKLM, r"SOFTWARE\PostgreSQL\Installations") else "not found in the registry"
    blocked = reg(HKLM, r"SOFTWARE\Policies\Microsoft\Edge", "DeveloperToolsAvailability")
    out["edge devtools"] = "blocked by policy" if blocked == 2 else "allowed"
    return out


def _bundle() -> str:
    """Check every shipped file against the manifest written when the bundle was built."""
    root = Path(__file__).resolve().parent.parent
    if not (root / MANIFEST).exists():
        return "not a built bundle (running from source)"
    bad = n = 0
    for line in (root / MANIFEST).read_text().splitlines():
        digest, name = line.split("  ", 1)
        n += 1
        f = root / name
        bad += not f.exists() or hashlib.sha256(f.read_bytes()).hexdigest() != digest
    return f"all {n} files match the manifest" if not bad else f"{bad} of {n} files DIFFER from the manifest"


def doctor(reach: list[str] = ()) -> list[str]:
    """The report, one fact a line."""
    facts = {"toolkit": __version__, "bundle": _bundle(), "python": sys.version.split()[0],
             "system": platform.platform(), "processor": platform.processor() or "?",
             "cores": os.cpu_count(), "user": os.environ.get("USERNAME") or os.environ.get("USER", "?"),
             "clock": time.strftime("%Y-%m-%d %H:%M:%S %z"), "time zone": time.tzname[0]}
    facts.update(_windows())
    for drive in ([f"{c}:\\" for c in "CDEFGH" if os.path.exists(f"{c}:\\")] if sys.platform == "win32" else ["/"]):
        d = shutil.disk_usage(drive)
        facts[f"disk {drive}"] = f"{d.total / 1e9:.0f} GB, {d.free / 1e9:.0f} GB free"
    facts["postgresql port"] = "open on this desktop (5432)" if _open("127.0.0.1", 5432) else "nothing listening on 5432"
    for target in reach:
        host, _, port = target.rpartition(":")
        try:
            started = time.perf_counter()
            guard.connect(host, int(port), 5).close()
            facts[f"reach {target}"] = f"open, {(time.perf_counter() - started) * 1000:.0f} ms"
        except guard.Refused as e:
            facts[f"reach {target}"] = f"refused by the toolkit: {e}"
        except OSError as e:
            facts[f"reach {target}"] = f"no answer ({e})"
    width = max(map(len, facts))
    return [f"{k:<{width}}  {v}" for k, v in facts.items()]


def _open(host: str, port: int) -> bool:
    try:
        socket.create_connection((host, port), 0.5).close()
        return True
    except OSError:
        return False
