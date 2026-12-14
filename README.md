# pids-toolkit

An offline toolkit for a pipeline intrusion detection (PIDS) proof of concept. On one
Windows desktop with no internet it records a controller's signal read-only, works out the
signal's format, turns it into a waterfall, lines it up with the alarm list, and trains and
times a model that says whether an alarm is a genuine intrusion or a nuisance.

It is one folder. Unzip it and run `pids.cmd <command>`; nothing is installed. Plant IT's
view of it is in [INSTALL.md](INSTALL.md).

## Rules

- No plant data, recordings, samples, screenshots or customer documents in this repository,
  ever. Code and made-up data only.
- Read-only towards the plant network, and plant (private) addresses only: `pids/guard.py`.
- Every shipped part is pinned by SHA-256 in `SOFTWARE_REGISTER.csv`.

## The road, in order

Each command writes into `--out` (default `out/<command>`) and has `--help`.

| Step | Command | What you get |
|---|---|---|
| 1 | `pids doctor` | This desktop: processor, memory, disk, Excel, PostgreSQL, whether DevTools is allowed. |
| 2 | `pids selftest` | Proof the install works: every step below, on made-up data, on this computer alone. |
| 3 | `pids alarms EXPORT.csv` | The alarm list read and profiled, whatever its columns are called. |
| 4 | `pids har PAGE.har` | Where the waterfall page gets its data, from a browser DevTools export. Its WebSocket frames become a recording, its subscribe messages `sent.json`. |
| 5 | `pids record ws://HOST/PATH --send out/har/stream-1/sent.json` | The stream, byte for byte, until Ctrl-C. Also `http://` (a page that polls), `tcp://HOST:PORT`, `udp://:PORT`, and `screen` when the stream cannot be reached. `--keep-gb` holds the newest part within a disk budget. |
| 6 | `pids probe out/recording` | `layout.json` (the frame format, to correct by hand if the pictures look wrong), pictures of the guess, and `format_description.txt`: the format's sizes, types and field names, no value from the data, to ask permission to take off site. If the probe cannot tell, `pids inspect out/recording` shows the frames raw. |
| 7 | `pids decode out/recording --layout out/probe/layout.json` | The waterfall. For screen pictures: `--box` and `--colorbar` (or `--cmap`) instead of a layout; run it without them first and it saves a picture to measure them on. |
| 8 | `pids match out/waterfall EXPORT.csv` | A clip of signal per alarm, each fibre's distance scale fitted from its own alarms (either direction along the chainage), how long before each alarm its signal began, and pictures with the alarms ringed. If nothing matches it says why: the times, or the channel numbers. |
| 9 | `pids train out/match` | The first model and its report: tested on alarms it never saw, at the line where no genuine alarm is missed. |
| 10 | `pids live ws://HOST/PATH --layout ... --model ...` | A verdict as each alarm arrives, with the activity, a likelihood and a reason, in `verdicts.csv`. |

`pids picture` draws any window of a waterfall. `pids simulate` runs a stand-in controller,
for working away from the plant.

When the alarm export is read wrongly (`pids alarms` prints what it took each column to be),
`--columns '{"verdict": "Status"}'` corrects it on `alarms`, `match` and `live` alike. It
reads chainage as `12+345`, digit grouping, 12-hour times and verdicts such as
"Non-Genuine" (a nuisance).

To see the stream with nothing installed: open the waterfall page in Edge, press F12,
choose Network, tick Preserve log, reload, wait a minute, then export a HAR. That is step 4.

## How a verdict is reached

A clip is the minute of signal before an alarm, 250 m either side of it, measured in
multiples of the usual noise at each point on the fibre. A clip with nothing above the noise
at the alarm's place is kept without being scored: the PIDS saw something there, so if we
do not, our place or clock is wrong, not the alarm. Eleven features describe it
(`pids/features.py`): how strong and how wide, whether it travels and how straight, whether
it strikes and how evenly. A random forest scores the clip from 0 to 1.

The line between answers is set for the one failure that matters. In testing, every alarm
is scored by a model that never saw it; the line goes at half the lowest score any genuine
alarm received. Below the line: **nuisance**. From the line to 0.5: **unsure**, and kept.
Above: **genuine**. An alarm whose signal is missing is kept. Nothing is ever suppressed or
acknowledged: the verdict is written beside the alarm.

## What has been tested, and what has not

Tested, by `pids selftest` and `tests/`, on Linux and on an offline Windows machine:
recording over WebSocket (with a subprotocol too), HTTP, TCP and UDP; the probe on five
frame formats it was not written around (integers and floats, either byte order,
compressed, JSON, base64), with other messages mixed in, and two fibres of different
lengths; exact decoding; the alarm reader on several export shapes; a station's two fibres
running opposite ways from a chainage far from zero, each fitted to within 1%; matching,
training and live verdicts in tens of milliseconds; the screen fallback, upright or sideways.

Not tested, because only the plant has them:

- **The real stream.** Every format here is ours. The probe is built for formats it has not
  seen, and the real one is still the main unknown. Not handled without a code change:
  frames that hold several lines each, or two quantities interleaved bin by bin; a byte
  stream (TCP) whose frames differ in size.
- **A real DevTools export.** `har` is tested against a file built to Chrome's documented
  shape, not one saved from Edge.
- **Detection quality.** The simulator's signal is a few lines of arithmetic. A model that
  separates it shows the plumbing works; it says nothing about real digging and real trains.
- **Windows 11 itself.** The offline test machine is Windows Server 2025, the same build.

## Working on it

```
python build.py --requirements > requirements.txt && pip install -r requirements.txt pytest
pytest                      # about 90 seconds; the self-test is one of the tests
python -m pids selftest
python build.py             # dist/pids-<version>.zip, with its SHA-256
```

| Path | What it holds |
|---|---|
| `pids/recording.py`, `record.py`, `har.py` | capture: the recording format, the five sources, the DevTools export |
| `pids/probe.py`, `layout.py` | the frame format: guessing it, and applying it |
| `pids/waterfall.py`, `screen.py` | the decoded signal, and recovering it from screen pictures |
| `pids/alarms.py`, `match.py` | the alarm list, and lining it up with the signal |
| `pids/features.py`, `model.py`, `live.py` | the verdict: features, training, and judging alarms as they arrive |
| `pids/simulator.py`, `selftest.py` | the stand-in controller and the end-to-end check |
| `pids/guard.py`, `doctor.py`, `cli.py` | plant addresses only, the machine report, the command line |
| `build.py`, `SOFTWARE_REGISTER.csv` | the transfer zip and every part in it |
| `testenv/` | an offline Windows machine and a controller on AWS, to test the zip as shipped |
