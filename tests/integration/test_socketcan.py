"""The real SocketCAN path. Needs vcan0:

sudo modprobe vcan && sudo ip link add vcan0 type vcan && sudo ip link set vcan0 up
"""

import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path

import pytest
from test_recording import record_and_kill

from cellwatch.agent.outbox import Outbox
from cellwatch.agent.reader import CanReader, FrameWriter

FLAGS = Path("/sys/class/net/vcan0/flags")


def vcan_is_up() -> bool:
    return FLAGS.exists() and bool(int(FLAGS.read_text(), 16) & 1)


pytestmark = [
    pytest.mark.socketcan,
    pytest.mark.skipif(not vcan_is_up(), reason="vcan0 is not available on this machine"),
]


@pytest.mark.skipif(not shutil.which("candump"), reason="can-utils is not installed")
def test_candump_shows_every_message_at_the_right_rate() -> None:
    seconds = 20
    dump = subprocess.Popen(["candump", "-L", "vcan0"], stdout=subprocess.PIPE, text=True)
    time.sleep(0.5)
    subprocess.run(
        [sys.executable, "-m", "cellwatch.sim.bms", "--interface", "vcan0", "--duration",
         str(seconds)], check=True, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    time.sleep(0.5)
    dump.terminate()
    output = dump.communicate()[0]
    counts = Counter(line.split()[2].split("#")[0] for line in output.splitlines())
    every_second = dict.fromkeys(("300", "310", "311", "312", "313", "330"), seconds)
    assert counts == every_second | {"320": seconds // 5, "3F0": seconds // 10}


@pytest.mark.skipif(not shutil.which("cansend"), reason="can-utils is not installed")
def test_kernel_filters_and_listen_only(tmp_path: Path) -> None:
    stop = threading.Event()
    outbox = Outbox(tmp_path / "o.db", 10**7)
    reader = CanReader("vcan0", stop)
    threads = [threading.Thread(target=reader.run),
               threading.Thread(target=FrameWriter(reader, outbox, stop).run)]  # fmt: skip
    for thread in threads:
        thread.start()
    transmitted = Path("/sys/class/net/vcan0/statistics/tx_packets")
    try:
        _wait(lambda: reader.state == "up")
        before = int(transmitted.read_text())
        for frame in ("300#01", "310#E40CE50CE30CE60C", "314#00", "555#00", "00000310#00"):
            subprocess.run(["cansend", "vcan0", frame], check=True)
        _wait(lambda: outbox.stats().frames >= 2)
        time.sleep(0.5)
        assert reader.received == 2, "the kernel must not even deliver other IDs"
        assert int(transmitted.read_text()) - before == 5, "only cansend may transmit"
    finally:
        stop.set()
        for thread in threads:
            thread.join()
    rows, _ = outbox.next_batch(10)
    assert [(r[2], r[3].hex()) for r in rows] == [(0x300, "01"), (0x310, "e40ce50ce30ce60c")]


def test_interface_down_and_up_again(tmp_path: Path) -> None:
    if subprocess.run(["ip", "link", "set", "vcan0", "up"], check=False).returncode:
        pytest.skip("needs the right to change vcan0")
    stop = threading.Event()
    reader = CanReader("vcan0", stop)
    thread = threading.Thread(target=reader.run)
    thread.start()
    try:
        _wait(lambda: reader.state == "up")
        subprocess.run(["ip", "link", "set", "vcan0", "down"], check=True)
        _wait(lambda: reader.state == "can_down")
        subprocess.run(["ip", "link", "set", "vcan0", "up"], check=True)
        _wait(lambda: reader.state == "up", 20)
    finally:
        subprocess.run(["ip", "link", "set", "vcan0", "up"], check=True)
        stop.set()
        thread.join()


def test_kill_9_during_recording_on_vcan(tmp_path: Path) -> None:
    record_and_kill("vcan0", tmp_path, rounds=4)


def _wait(condition: object, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not condition():  # type: ignore[operator]
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)
