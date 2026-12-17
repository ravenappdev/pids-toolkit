# pids-toolkit

An offline toolkit for a pipeline intrusion detection (PIDS) proof of concept. On one
Windows desktop with no internet it does three things: reads the alarm list the PIDS
exports, records the feed the waterfall screen receives and writes it out as JSON, and
pairs every alarm with the feed's own event and signal at its place and time.

It is one folder. Unzip it and run `pids.cmd <command>`; nothing is installed. Plant IT's
view of it is in [INSTALL.md](INSTALL.md).

## Rules

- No plant data, recordings, samples, screenshots or customer documents in this repository,
  ever. Code and made-up data only.
- Read-only towards the plant network, and plant (private) addresses only: `pids/guard.py`.
- Every shipped part is pinned by SHA-256 in `SOFTWARE_REGISTER.csv`.

## The four commands

Each writes into `--out` (default `out/<command>`) and has `--help`.

| Command | What you get |
|---|---|
| `pids record ws://HOST:PORT/PATH` | The stream, byte for byte, in `out/recording`, until Ctrl-C. Give the address as the waterfall page uses it (DevTools, Network, the WebSocket row). `ws://` or `wss://` either way: if the address speaks the other, or only older TLS, it connects as it can and says so. `--send` for what the page sends to start the stream, `--header` for a login, `--keep-gb` to hold the newest part within a disk budget. |
| `pids dump out/recording` | The recording as JSON in `out/dump`: one file per kind of message (`<kind>.jsonl`, one message a line, whole), a table (`<kind>.csv`) for kinds that are fields only, such as events and status, and `fields.txt`: every key of every kind and what it holds, with no value from the data. `--minutes 0 10` for a part. |
| `pids alarms EXPORT.csv` | The alarm list read (CSV or Excel), whatever its columns are called: which column it took for the time, place, channel and verdict, every column and how full it is, and counts by verdict, type and place. |
| `pids pair out/dump EXPORT.csv` | The alarm list paired with the dumped feed, by place and time, in `out/pair`. `pairs.csv`: one row per alarm with the feed event it belongs to (its track, first and last time, kinds, confidence), how many seconds after the feed the alarm's time is, how far apart they lie, and the signal's peak near it. `feed_only.csv`: what the feed followed that has no alarm in the list. `feed_events.csv`: every event message, all its fields, with its alarm's ID. `signal/`: per alarm, a table of the signal around it (a row per moment, a column per bin). |

A `.rec` file is one segment of a recording: every command takes the folder, never the file.

`pair` assumes nothing about the two clocks. The feed is live; the list may be written
minutes later, or on another clock, and may leave alarms out. Event messages are gathered
into tracks (by their track id, or by staying at one place); the time difference most
alarm-and-track pairings share is measured and allowed for; each alarm takes the track at
its place (`--within-m`, 250) that agrees best in time (`--within-s`, 300). It prints what
it measured. `--any-channel` when the list numbers the fibres differently from the feed. `--clock-offset` sets the difference by hand. Feed times that name no zone
are placed by their arrival times. The list and the feed must give place in the same
measure: if they do not, nothing pairs and it says so.

When the alarm list is read wrongly, `--columns '{"position": "Position"}'` corrects it on
`alarms` and `pair` alike. It reads chainage as `12+345`, digit grouping, 12-hour times and
verdicts such as "Non-Genuine" (a nuisance).

`pids doctor` reports the desktop and checks the bundle; `pids selftest` proves the install.

## For a closer look, and for what comes next

| Command | Use |
|---|---|
| `pids inspect out/recording` | The frames raw: how many of each size, the first few in hex or text. |
| `pids har PAGE.har` | Where a page gets its data, from a browser DevTools export; its WebSocket frames become a recording and its subscribe messages `sent.json` for `record --send`. DevTools often keeps only part of long messages, so record the stream itself for the data. |
| `pids probe`, `decode`, `picture` | The format worked out (`layout.json`, to correct by hand), the signal decoded, and any window of it drawn. |
| `pids match out/recording EXPORT.csv` | For a model: each alarm's clip of signal, measured against the noise (`matches.csv`, `clips/`), and a picture per channel with the alarms ringed. It works the format out itself and uses the bin size and start the signal messages give; `--fit` fits the scale from the alarms instead (a list in chainage, frames in fibre distance); `--clock-offset` as `pair` measured it. |
| `pids train out/match`, `pids live` | A first genuine-versus-nuisance model, tested on alarms it never saw, and verdicts as alarms arrive. |
| `pids record http://`, `tcp://`, `udp://` | For a page that polls, a byte stream, datagrams. |
| `pids simulate` | A stand-in controller, for working away from the plant. `--format typed` speaks JSON messages by kind. |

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
recording over WebSocket (with a subprotocol, the scheme given wrongly, and TLS only older
than Python's defaults), HTTP, TCP and UDP; a stream of JSON messages by kind, its keys
spelt three ways and its time written three ways, dumped whole and paired with an alarm
list that runs minutes late, sits in another time zone and leaves alarms out; the probe on five more frame formats (integers and floats, either byte order,
compressed, JSON, base64), with other messages mixed in, and two fibres of different
lengths; exact decoding; the alarm reader on several export shapes; a station's two fibres
running opposite ways from a chainage far from zero, each fitted to within 1%; matching,
training and live verdicts in tens of milliseconds.

Not tested, because only the plant has them:

- **The real stream.** The stand-in follows the shape of a real one as noted on site (key
  names and structure, no values), but every byte here is ours. Not handled without a code
  change: signal messages that hold several lines each, or more than one kind of signal on
  a channel (set `only` in `layout.json` to keep one); a byte stream (TCP) whose frames
  differ in size.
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
| `pids/recording.py`, `record.py`, `har.py`, `messages.py` | capture: the recording format, the sources, the DevTools export, JSON messages by kind |
| `pids/probe.py`, `layout.py` | the frame format: guessing it, and applying it |
| `pids/waterfall.py` | the decoded signal |
| `pids/alarms.py`, `pair.py`, `match.py` | the alarm list, pairing it with the feed's events and signal, and cutting its clips for a model |
| `pids/features.py`, `model.py`, `live.py` | the verdict: features, training, and judging alarms as they arrive |
| `pids/simulator.py`, `selftest.py` | the stand-in controller and the end-to-end check |
| `pids/guard.py`, `doctor.py`, `cli.py` | plant addresses only, the machine report, the command line |
| `build.py`, `SOFTWARE_REGISTER.csv` | the transfer zip and every part in it |
| `testenv/` | an offline Windows machine and a controller on AWS, to test the zip as shipped |
