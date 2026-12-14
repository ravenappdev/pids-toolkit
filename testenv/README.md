# Test rig

A stand-in for the plant: a Windows machine with no route to the internet, and beside it a
machine playing the controller. Everything on it is synthetic.

| Piece | What it is |
|---|---|
| `stack.yaml` | The AWS stack: a private network with no internet gateway, the Windows desktop (4 cores, 16 GB), the controller (Linux), one bucket as the transfer path. Reached only through Systems Manager. |
| `../sim/controller.py` | The controller: a waterfall page, a WebSocket stream (binary lines, JSON health and alarms) and a rolling alarm CSV, from a timetable of trains, vehicles, tractors, pumps, walkers, manual digs and excavators. `/truth.json` is the answer key. |
| `requirements-lock*.txt` | The 30 core and 5 optional libraries, pinned by SHA-256, generated from the software register. |
| `desktop_install.cmd` | The install as the note describes it, run as a non-admin user. |
| `e2e_check.py` | Record, decode, line up with alarms, features, model, timing, ONNX, screen capture. A stand-in for the toolkit's own commands until its source is here. |

## What the rig is not

- **Not Windows 11.** AWS offers no Windows 11 image; this is Windows Server 2025, the same build
  (26100). Known differences: Server forbids per-user MSI installs to non-admins by default
  (set `DisableMSI=0` to match Windows 11), and ONNX Runtime prints an "unsupported Windows" warning.
- **Not the vendor's format.** The frame layout in `controller.py` is ours. Line rate (4 per second),
  bin size (5 m) and fibre length (40 km a channel) are guesses; all three are flags.
- **Not evidence about detection.** The signal is drawn by a few lines of arithmetic. A model
  separating it says the plumbing works, nothing more.

## Run it

```
aws cloudformation create-stack --stack-name pids-poc-test --template-body file://testenv/stack.yaml --capabilities CAPABILITY_IAM
```

1. Build the bundle: `pip download --only-binary=:all: --platform win_amd64 --python-version 3.12 --no-deps --require-hashes -r <both locks> -d wheels`, add the Python installer, the locks, `e2e_check.py` and `desktop_install.cmd`, zip it, put it in the bucket.
2. Controller: copy `controller.py` and the pure-Python `websockets` wheel from the bucket, unpack the wheel, `PYTHONPATH=vendor python3 controller.py`.
3. Desktop: fetch the zip with a signed link on S3's **regional** address (`curl.exe --ssl-no-revoke`: an offline machine cannot look up certificate revocation), check its SHA-256, unzip, run `desktop_install.cmd` then
   `.venv\Scripts\python e2e_check.py --controller <ip>:8080 --out C:\raven\out --seconds 1200 --optional`
   as a non-admin user **inside a logged-in desktop session** (a scheduled task with an interactive principal); the Python installer and screen capture both need one.

## Take it down

```
aws s3 rm s3://pids-poc-test-<account>/ --recursive
aws cloudformation delete-stack --stack-name pids-poc-test
```
