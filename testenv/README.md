# Test rig

A stand-in for the plant on AWS: a Windows machine with no route to the internet, and beside
it a machine playing the controller. Everything on it is made up. It tests the zip exactly
as it would be handed over.

| Piece | What it is |
|---|---|
| `stack.yaml` | A private network with no internet gateway, the Windows desktop (4 cores, 16 GB), the controller (Linux), and one bucket as the transfer path. Reached only through Systems Manager. |
| `road.cmd` | The whole road on the desktop: `doctor`, `selftest`, then every way in recorded at once (stream, byte stream, datagrams, polled page, screen) and carried through to a model and live verdicts. |
| `subscribe.json` | What the stand-in's page sends to start its stream, in the form `pids har` writes it. |

## What the rig is not

- **Not Windows 11.** AWS offers no Windows 11 image; this is Windows Server 2025, the same
  build (26100). Server is the stricter of the two: it forbids non-admin installers by
  default, which is why the toolkit has none.
- **Not the vendor's format**, and **not evidence about detection**: see the main README.

## Run it

```
aws cloudformation create-stack --stack-name pids-poc-test --template-body file://testenv/stack.yaml --capabilities CAPABILITY_IAM
python build.py
```

1. **Controller.** Put `pids/` and the `numpy` and `websockets` wheels for its Python in the
   bucket, unpack them into one folder there, and run
   `python3 -m pids simulate --host 0.0.0.0 --event-every 4 --station-km 120 --tcp 9000 --udp <desktop ip>:9001`
   (a station mid-pipeline, its two fibres running opposite ways, as a real one's do).
2. **Desktop.** Fetch the zip with a signed link on S3's **regional** address
   (`curl.exe --ssl-no-revoke`: an offline machine cannot look up certificate revocation),
   check its SHA-256, and unpack it with `tar -xf`. As administrator, once: a non-admin user
   who logs in by itself, and an inbound firewall rule for UDP 9001.
3. As that user, **inside its logged-in session** (a scheduled task with an interactive
   principal; screen capture needs a desktop):
   `road.cmd C:\pids-0.1.0 <controller ip> C:\out <screen width> <screen height>`.
   `pids.cmd doctor` prints the screen's size. It takes about half an hour and ends with
   `ROAD COMPLETE`.

## Take it down

```
aws s3 rm s3://pids-poc-test-<account>/ --recursive
aws cloudformation delete-stack --stack-name pids-poc-test
```
