#!/usr/bin/env python3
"""Build the transfer zip: one folder that runs on an offline Windows desktop as unzipped.

    python build.py                 build dist/pids-<version>.zip (needs the internet, to fetch the parts)
    python build.py --requirements  print the pinned libraries, for a development install

Inside the zip: a private Python (the embeddable package, never installed), the libraries
already in place, the toolkit's source, and pids.cmd. Nothing is installed on the desktop
and nothing is downloaded there. Every part is fetched by its SHA-256 from
SOFTWARE_REGISTER.csv, and every file in the result is listed in MANIFEST.sha256.

The folder is never written to once unzipped, so the manifest stays checkable for good:
the libraries ship compiled (in a form Python trusts without comparing file dates, which
unzipping changes), and the launcher tells Python not to write compiled files of its own.
The toolkit's source ships uncompiled, so an edit made on site takes effect.
"""

import compileall
import csv
import hashlib
import importlib.util
import py_compile
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PTH = "python312.zip\n.\nLib\\site-packages\n..\n"          # the last line is the folder holding pids/
LAUNCHER = '@echo off\r\n"%~dp0runtime\\python.exe" -B -m pids %*\r\n'


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def register():
    with open(ROOT / "SOFTWARE_REGISTER.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return rows[0], rows[1:]                                 # the Python runtime, then the libraries


def build(dist: Path) -> Path:
    sys.path.insert(0, str(ROOT))
    from pids import __version__
    if importlib.util.MAGIC_NUMBER != b"\xcb\r\r\n":
        sys.exit("build with Python 3.12, the version shipped: the libraries are compiled here")
    python, libraries = register()
    parts = dist / "parts"
    folder = dist / f"pids-{__version__}"
    shutil.rmtree(folder, ignore_errors=True)
    parts.mkdir(parents=True, exist_ok=True)

    embed = parts / python["file"]
    if not embed.exists():
        urllib.request.urlretrieve(python["source"], embed)
    if sha256(embed) != python["sha256"]:
        sys.exit(f"{embed.name} does not match the register's SHA-256")
    with zipfile.ZipFile(embed) as z:
        z.extractall(folder / "runtime")
    (folder / "runtime" / "python312._pth").write_text(PTH)

    lock = parts / "requirements.txt"
    lock.write_text("".join(f"{r['package']}=={r['version']} --hash=sha256:{r['sha256']}\n" for r in libraries))
    site = folder / "runtime" / "Lib" / "site-packages"
    pip = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--no-deps", "--no-compile",
           "--require-hashes", "--only-binary=:all:", "--platform", "win_amd64", "--python-version", "3.12",
           "--implementation", "cp", "--target", str(site), "-r", str(lock)]
    subprocess.run(pip, check=True)                          # pip refuses any file whose hash is not the register's
    shutil.rmtree(site / "bin", ignore_errors=True)
    compileall.compile_dir(site, quiet=2, workers=0, invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)

    shutil.copytree(ROOT / "pids", folder / "pids", ignore=shutil.ignore_patterns("__pycache__"))
    (folder / "pids.cmd").write_bytes(LAUNCHER.encode())
    for name in ("README.md", "INSTALL.md", "SOFTWARE_REGISTER.csv"):
        shutil.copy(ROOT / name, folder / name)
    files = sorted(p for p in folder.rglob("*") if p.is_file())
    (folder / "MANIFEST.sha256").write_text("".join(f"{sha256(p)}  {p.relative_to(folder).as_posix()}\n" for p in files))

    archive = dist / f"{folder.name}.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in sorted(folder.rglob("*")):
            if p.is_file():
                z.write(p, Path(folder.name) / p.relative_to(folder))
    print(f"{archive}  {archive.stat().st_size / 1e6:.0f} MB, {len(files) + 1} files\nSHA-256  {sha256(archive)}")
    return archive


if __name__ == "__main__":
    if "--requirements" in sys.argv:
        print("".join(f"{r['package']}=={r['version']}\n" for r in register()[1]), end="")
    else:
        build(ROOT / "dist")
