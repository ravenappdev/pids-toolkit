# Install note for plant IT

For one offline Windows 10 or 11 desktop used for a proof of concept. Not for any PIDS
controller, alarm server or other plant machine.

## What it is

A command-line toolkit, written in Python, that helps a visiting team to: read the alarm
lists the PIDS exports; record the waterfall data the PIDS web screen already receives, to
learn its format; and line recorded signal up with alarms and try a first classifier.

The folder holds everything it needs, including its own copy of Python. All of the
toolkit's own code is in the `pids` folder as plain, readable Python.

## What it does and does not do

- **Nothing is installed.** There is no installer, no registry change, no service, no
  scheduled task, no driver, no PATH change. It needs no administrator rights.
- **Read-only towards the PIDS.** It sends no command to a controller or server. It receives
  what the existing web screen already receives. The only thing it ever sends is the same
  subscribe message the web screen sends, and only when the operator supplies it.
- **Plant addresses only.** Before any connection the code checks that the address is
  private, loopback or link-local (10.x, 172.16-31.x, 192.168.x, 127.x, 169.254.x) and
  refuses anything else (`pids/guard.py`, 30 lines). It follows no redirects and uses no proxy.
- **No internet.** Nothing is downloaded, at any time. Nothing reports anywhere.
- **No listening ports**, with two exceptions the operator starts by hand: `selftest` runs a
  test server on 127.0.0.1 for about two minutes, and `record udp://:PORT` listens for
  datagrams on the port named.
- **Writes only where told**: the folder given with `--out` (by default `out\` in the
  current folder). It never changes its own files, so `pids.cmd doctor` can check every
  shipped file against `MANIFEST.sha256` at any time.
- **Screen capture** (`record screen`) takes pictures of this desktop's own screen, only
  while the command runs.

## What is in the folder

| Item | What it is |
|---|---|
| `runtime\` | Python 3.12.10, the official embeddable package from python.org, with 18 open-source libraries already in place |
| `pids\` | the toolkit's source code |
| `pids.cmd` | runs a command: `pids.cmd <command>` |
| `SOFTWARE_REGISTER.csv` | every component: version, licence, purpose, original file name, SHA-256, source |
| `MANIFEST.sha256` | the SHA-256 of every file in the folder |
| `README.md`, `INSTALL.md` | the user guide and this note |

The libraries are under permissive licences (BSD, MIT, Apache 2.0, PSF and similar).

## Steps (about two minutes)

1. Check the zip against the SHA-256 sent separately: `certutil -hashfile pids-0.1.0.zip SHA256`.
2. Scan it with your usual antivirus, then unzip it anywhere the user can write, for example `D:\pids-0.1.0`.
3. In a Command Prompt in that folder run `pids.cmd doctor`. One line reads
   "all N files match the manifest".
4. Run `pids.cmd selftest`. It exercises every function on made-up data, on this computer
   alone, and ends with "RESULT: 15 of 15 steps passed". If not, please send back the
   `out\selftest` folder.

## Removing it

Delete the folder. Nothing else was changed.

## Access the visiting team will ask about

To record the waterfall stream the desktop must reach the address the waterfall web screen
uses, with the same access a browser has. If the desktop is kept off that network, the team
will work from alarm lists and from pictures of a screen showing the waterfall.
`record udp://:PORT` needs an inbound firewall rule for that port, which only an
administrator can add.
