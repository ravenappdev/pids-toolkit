"""The toolkit's tests. The self-test is the main one: it walks every step against the simulator."""

import datetime as dt

import pytest

from pids import alarms, guard
from pids.recording import BINARY, Recording, Writer
from pids.selftest import selftest


def test_the_whole_road(tmp_path):
    assert selftest(tmp_path, quick=True), (tmp_path / "selftest_report.txt").read_text()


def test_a_recording_survives_a_crash_and_a_restart(tmp_path):
    with Writer(tmp_path, "ws://x", segment_mb=0.001) as w:
        for n in range(50):
            w.write(BINARY, bytes([n]) * 100, float(n))
    last = sorted(tmp_path.glob("seg-*.rec"))[-1]
    last.write_bytes(last.read_bytes()[:-30])                       # the power went mid-frame
    with Writer(tmp_path, "ws://x") as w:                           # and the recorder was started again
        w.write(BINARY, b"after", 99.0)
    frames = list(Recording(tmp_path).frames())
    assert [f.t for f in frames] == [float(n) for n in range(49)] + [99.0]


def test_a_recording_kept_to_a_size_drops_its_oldest_part(tmp_path):
    with Writer(tmp_path, "ws://x", segment_mb=0.01, keep_gb=0.00003) as w:
        for n in range(100):
            w.write(BINARY, bytes(1000), float(n))
    times = [f.t for f in Recording(tmp_path).frames()]
    assert times[-1] == 99.0 and times[0] > 0 and len(times) < 60


def test_alarm_lists_in_other_shapes(tmp_path):
    semicolons = tmp_path / "a.csv"
    semicolons.write_text("Event ID;Start Time;Distance (m);Channel;Result\n"
                          "7;2026-12-17T09:15:02Z;12500;2;Genuine intrusion\n"
                          "8;not a time;1;1;x\n")
    found, info = alarms.load(semicolons)
    assert info["skipped"] == 1 and info["position_unit"] == "m"
    assert (found[0].pos_m, found[0].channel, found[0].verdict) == (12500.0, 2, "genuine")
    assert found[0].t == dt.datetime(2026, 12, 17, 9, 15, 2, tzinfo=dt.timezone.utc).timestamp()

    import openpyxl
    book = openpyxl.Workbook()
    book.active.append(["Monthly alarm report"])
    book.active.append(["Alarm No", "Raised", "Chainage KM", "Fibre", "Field Verification"])
    book.active.append([1, dt.datetime(2026, 12, 17, 14, 45), 3.25, "Line 1", "Nuisance - tractor"])
    book.save(tmp_path / "a.xlsx")
    found, info = alarms.load(tmp_path / "a.xlsx")
    assert info["header_row"] == 2 and found[0].pos_m == 3250.0 and found[0].verdict == "nuisance"
    assert found[0].t == dt.datetime(2026, 12, 17, 9, 15, tzinfo=dt.timezone.utc).timestamp()   # 14:45 at +05:30

    day_first = alarms.parse_time("03/04/2026 10:00:00 GMT+0530", dt.timezone.utc)                 # 3 April
    month_first = alarms.parse_time("03/04/2026 10:00:00 GMT+0530", dt.timezone.utc, month_first=True)   # 4 March
    assert day_first - month_first == 30 * 86400


@pytest.mark.parametrize("address", ["8.8.8.8", "1.1.1.1", "2001:4860:4860::8888"])
def test_public_addresses_are_refused(address):
    with pytest.raises(guard.Refused):
        guard.plant_ip(address)


@pytest.mark.parametrize("address", ["10.1.2.3", "172.16.0.9", "192.168.1.1", "127.0.0.1", "169.254.7.7"])
def test_plant_addresses_are_allowed(address):
    assert guard.plant_ip(address) == address
