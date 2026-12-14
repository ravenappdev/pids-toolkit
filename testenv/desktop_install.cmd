@echo off
rem Runs on the test desktop as a standard (non-admin) user, from the unzipped bundle folder.
rem Mirrors the install note: per-user Python, a venv beside it, libraries from the wheels folder only.
cd /d %~dp0
python-3.12.10-amd64.exe /quiet InstallAllUsers=0 PrependPath=0 Include_pip=1 Include_launcher=0 Include_test=0 Include_doc=0
echo installer exit %errorlevel%   (1625 = per-user installs forbidden by policy, 1601 = no desktop session)
set PY=%LocalAppData%\Programs\Python\Python312\python.exe
"%PY%" --version || exit /b 11
"%PY%" -m venv .venv || exit /b 12
.venv\Scripts\python -m pip install --no-index --find-links wheels --require-hashes -r requirements-lock.txt --disable-pip-version-check -q || exit /b 13
.venv\Scripts\python -m pip install --no-index --find-links wheels --require-hashes -r requirements-lock-optional.txt --disable-pip-version-check -q || exit /b 14
echo done
