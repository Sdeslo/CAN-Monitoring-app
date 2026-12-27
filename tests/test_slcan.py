import random
import threading
import time
from contextlib import nullcontext
from itertools import pairwise

import pytest

from can_monitor.buses import slcan
from can_monitor.buses.bus import (
    BusError,
    BusHealth,
    BusSettings,
    BusState,
    LineError,
    Mode,
    SendError,
)
from can_monitor.buses.slcan import AdapterClock, SlcanBus, format_frame, parse_frame, parse_status
from can_monitor.core.frame import Frame

SETTINGS = BusSettings(bitrate=500_000, data_bitrate=2_000_000, mode=Mode.NORMAL)


class FakePort:
    """Answers commands like the firmware, and sends `frames` once the channel is open. Its
    firmware is too old for timestamps and bus errors, unless told otherwise."""

    def __init__(
        self,
        frames: bytes = b"",
        refuse: bytes | None = None,
        is_silent: bool = False,
        has_timestamps: bool = False,
        status: bytes = b"",
    ):
        self.status = status
        self._lock = threading.Lock()
        self.commands: list[bytes] = []
        self.is_closed = False
        self.incoming = b""
        self._frames = frames
        self._refuse = refuse
        self._is_silent = is_silent
        self._has_timestamps = has_timestamps

    @property
    def in_waiting(self) -> int:
        return len(self.incoming)

    def read(self, size: int = 1) -> bytes:
        with self._lock:
            data, self.incoming = self.incoming[:size], self.incoming[size:]
        return data

    def write(self, data: bytes) -> None:
        with self._lock:
            self._answer(data)

    def _answer(self, data: bytes) -> None:
        for command in data.split(b"\r")[:-1]:
            self.commands.append(command)
            if self._is_silent:
                continue
            if command == self._refuse or (command == b"Z1" and not self._has_timestamps):
                self.incoming += b"\a"
            elif command in (b"O", b"L"):
                self.incoming += self._frames
            elif command == b"E":
                self.incoming += self.status or b"\a"
            elif command == b"V":
                self.incoming += b"V0100\r"

    def close(self) -> None:
        self.is_closed = True


@pytest.mark.parametrize(
    ("line", "frame"),
    [
        (b"t12320AFF", Frame(1, 0x123, b"\x0a\xff", 2)),
        (b"T18FF50E5101", Frame(1, 0x18FF50E5, b"\x01", 1, is_extended=True)),
        (b"r7DF8", Frame(1, 0x7DF, b"", 8, is_remote=True)),
        (b"d1009" + b"AB" * 12, Frame(1, 0x100, b"\xab" * 12, 12, is_fd=True)),
        (
            b"B00000100F" + b"01" * 64,
            Frame(1, 0x100, b"\x01" * 64, 64, True, False, True, True),
        ),
    ],
)
def test_every_kind_of_frame_is_read(line, frame):
    assert parse_frame(line, 1) == frame
    assert format_frame(frame).encode() == line


@pytest.mark.parametrize(
    "line",
    [
        b"",
        b"V0100",
        b"\a",
        b"t12",
        b"t1232AA",  # a data byte is missing
        b"t1231AABB",  # a byte too many
        b"t8001AA",  # larger than 11 bits
        b"t1239" + b"00" * 12,  # classic CAN holds 8 bytes at most
        b"t1231 A",
        b"t1_31AA",
        b"T200000000",
    ],
)
def test_a_damaged_line_is_not_a_frame(line):
    assert parse_frame(line, 1) is None


def test_a_frame_split_between_two_reads_is_kept():
    port = FakePort()
    bus = SlcanBus(port, SETTINGS, clock=lambda: 5.0)
    port.incoming = b"t1231AA\rt12"
    assert bus.read() == [Frame(5.0, 0x123, b"\xaa", 1)]
    port.incoming = b"41BB\r"
    assert bus.read() == [Frame(5.0, 0x124, b"\xbb", 1)]
    assert bus.malformed_count == 0


def test_a_damaged_line_is_counted():
    port = FakePort()
    bus = SlcanBus(port, SETTINGS)
    port.incoming = b"t12AA\r"
    assert bus.read() == []
    assert bus.malformed_count == 1


def test_the_adapters_timestamps_space_the_frames_instead_of_the_usb_delays():
    now_s = 1000.0
    port = FakePort(has_timestamps=True)
    bus = SlcanBus(port, SETTINGS, clock=lambda: now_s)
    # 59.990 s, then 10 ms later, when the adapter's count starts over.
    port.incoming = b"t1231AAEA56\r"
    frames = bus.read()
    now_s = 1000.017
    port.incoming = b"t1231BB0000\rr12380005\r"
    frames += bus.read()
    assert [frame.time_s for frame in frames] == pytest.approx([1000.0, 1000.010, 1000.015])
    assert [frame.data for frame in frames] == [b"\xaa", b"\xbb", b""]
    assert bus.malformed_count == 0
    assert port.commands.index(b"Z1") < port.commands.index(b"O")


def test_an_adapter_without_timestamps_still_connects():
    port = FakePort()
    bus = SlcanBus(port, SETTINGS, clock=lambda: 5.0)
    port.incoming = b"t1231AA\r"
    assert bus.read() == [Frame(5.0, 0x123, b"\xaa", 1)]


@pytest.mark.parametrize("line", [b"t1231AA", b"t1231AAEA60", b"t1231AA00G0", b"t1231A0000", b"12"])
def test_a_line_with_a_damaged_timestamp_is_counted(line):
    port = FakePort(has_timestamps=True)
    bus = SlcanBus(port, SETTINGS)
    port.incoming = line + b"\r"
    assert bus.read() == []
    assert bus.malformed_count == 1


def test_the_longest_frame_fits_with_its_timestamp():
    port = FakePort(has_timestamps=True)
    bus = SlcanBus(port, SETTINGS)
    port.incoming = b"B00000100F" + b"01" * 64 + b"1234"
    assert bus.read() == []
    port.incoming = b"\r"
    assert [frame.length for frame in bus.read()] == [64]
    assert bus.malformed_count == 0


def test_the_adapters_clock_follows_a_drifting_pc_clock_without_disturbing_the_spacing():
    """Three hours of a frame every 100 ms, 80 ppm of drift and up to 8 ms of USB delay."""
    clock, delays = AdapterClock(), random.Random(1)
    count = 3 * 36_000
    true_times_s = [1_000_000 + i * 0.1 * (1 + 80e-6) for i in range(count)]
    times_s = [
        clock.unix_time_s(i * 100 % 60_000, true_times_s[i] + delays.uniform(0, 0.008))
        for i in range(count)
    ]
    steps_s = [b - a for a, b in pairwise(times_s)]
    assert min(steps_s) > 0.0999 and max(steps_s) < 0.1001
    assert max(abs(a - b) for a, b in zip(times_s, true_times_s, strict=True)) < 0.010


def test_the_adapters_clock_survives_a_long_silence_and_a_changed_pc_clock():
    clock = AdapterClock()
    assert clock.unix_time_s(1_000, 5_000.0) == 5_000.0
    # 10 minutes and 2 s later, read 3 ms late.
    assert clock.unix_time_s(3_000, 5_602.003) == pytest.approx(5_602.0, abs=0.004)
    # The PC's clock is set one hour back.
    assert clock.unix_time_s(4_000, 2_003.0) == pytest.approx(2_003.0, abs=0.004)


def test_a_pc_that_reads_late_does_not_move_the_frames():
    clock = AdapterClock()
    clock.unix_time_s(0, 5_000.0)
    assert clock.unix_time_s(100, 5_002.0) == pytest.approx(5_000.1, abs=0.001)


def test_frames_that_arrive_while_connecting_are_kept():
    bus = SlcanBus(FakePort(frames=b"t1230\r"), SETTINGS)
    assert [frame.can_id for frame in bus.read()] == [0x123]


@pytest.mark.parametrize(
    ("mode", "commands"),
    [(Mode.NORMAL, [b"O"]), (Mode.LISTEN_ONLY, [b"L"]), (Mode.LOOPBACK, [b"M2", b"O"])],
)
def test_the_channel_opens_in_the_chosen_mode(mode, commands):
    port = FakePort()
    SlcanBus(port, BusSettings(500_000, 5_000_000, mode))
    assert port.commands[-(len(commands) + 5) :] == [b"S6", b"Y5", *commands, b"V", b"E", b"V"]


def test_a_refused_setting_fails_and_releases_the_port():
    port = FakePort(refuse=b"S6")
    with pytest.raises(BusError, match="refused"):
        SlcanBus(port, SETTINGS)
    assert port.commands[-1] == b"C"
    assert port.is_closed


def test_a_port_that_is_not_the_adapter_fails():
    port = FakePort(is_silent=True)
    with pytest.raises(BusError, match="No answer"):
        SlcanBus(port, SETTINGS)
    assert port.is_closed


def test_the_bus_status_is_read():
    assert parse_status(b"E23800A0012") == BusHealth(
        BusState.PASSIVE, LineError.NO_ACK, tx_errors=128, rx_errors=10, lost_count=18
    )


@pytest.mark.parametrize(
    "line", [b"E", b"E0000000", b"E00000000000", b"E4000000000", b"E0700000000", b"E00 0000000"]
)
def test_a_damaged_bus_status_is_refused(line):
    assert parse_status(line) is None


@pytest.fixture
def fast_status(monkeypatch):
    monkeypatch.setattr(slcan, "STATUS_PERIOD_S", 0.005)
    monkeypatch.setattr(slcan, "STATUS_HOLD_S", 0.2)


def read_until(bus: SlcanBus, condition) -> list[Frame]:
    frames = []
    deadline_s = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline_s
        frames += bus.read()
        time.sleep(0.001)
    return frames


def test_a_short_bus_off_stays_shown_a_moment_then_clears(fast_status):
    port = FakePort(has_timestamps=True, status=b"E0000000000\r")
    bus = SlcanBus(port, SETTINGS)
    assert bus.health.state is BusState.OK and bus.health.problem == ""
    port.status = b"E33F8000000\r"
    read_until(bus, lambda: bus.health.state is BusState.BUS_OFF)
    port.status = b"E0000000002\r"
    read_until(bus, lambda: bus.health.lost_count == 2)
    assert bus.health.state is BusState.BUS_OFF and "Bus off" in bus.health.problem
    assert bus.health.tx_errors == 0
    read_until(bus, lambda: bus.health.state is BusState.OK)
    assert bus.health.problem == "" and bus.malformed_count == 0
    bus.close()
    assert port.commands[-1] == b"C" and port.is_closed


def test_firmware_without_bus_status_is_asked_only_once(fast_status):
    port = FakePort()
    bus = SlcanBus(port, SETTINGS)
    time.sleep(0.05)
    bus.read()
    assert port.commands.count(b"E") == 1
    assert bus.health is None and bus.send_problem == ""


def test_a_sent_frame_reaches_the_adapter_and_comes_back_marked():
    port = FakePort()
    bus = SlcanBus(port, SETTINGS, clock=lambda: 7.0)
    bus.send(Frame(0, 0x123, b"\x0a", 1))
    assert port.commands[-1] == b"t12310A"
    assert bus.read() == [Frame(7.0, 0x123, b"\x0a", 1, is_sent=True)]
    assert bus.send_problem == ""


def test_the_adapter_giving_up_on_a_frame_is_a_send_problem_not_a_bad_frame():
    port = FakePort(refuse=b"t12310A")
    bus = SlcanBus(port, SETTINGS)
    bus.send(Frame(0, 0x123, b"\x0a", 1))
    bus.read()
    assert "acknowledges" in bus.send_problem
    assert bus.malformed_count == 0


def test_listen_only_never_writes_a_frame():
    port = FakePort()
    bus = SlcanBus(port, BusSettings(500_000, 2_000_000, Mode.LISTEN_ONLY))
    commands = list(port.commands)
    with pytest.raises(SendError):
        bus.send(Frame(0, 0x123, b"", 0))
    assert not bus.can_send and port.commands == commands


def test_loopback_shows_a_sent_frame_once():
    port = FakePort()
    bus = SlcanBus(port, BusSettings(500_000, 2_000_000, Mode.LOOPBACK))
    bus.send(Frame(0, 0x123, b"\x0a", 1))
    port.incoming += b"t12310A\r"
    assert [frame.is_sent for frame in bus.read()] == [True]


class ReadThread:
    """Reads the bus like the session does while another thread waits for an answer."""

    def __init__(self, bus: SlcanBus) -> None:
        self._bus = bus
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._bus.read()
            time.sleep(0.001)

    def __enter__(self) -> None:
        self._thread.start()

    def __exit__(self, *_) -> None:
        self._stop.set()
        self._thread.join()


def test_the_termination_can_be_switched_while_connected():
    port = FakePort()
    bus = SlcanBus(port, SETTINGS)
    with ReadThread(bus):
        bus.set_termination(True)
        bus.set_termination(False)
    assert [c for c in port.commands if c.startswith(b"term")] == [b"term1", b"term0"]
    assert bus.malformed_count == 0


def test_a_refused_termination_is_not_mistaken_for_a_frame_that_was_not_sent():
    port = FakePort(refuse=b"term1")
    bus = SlcanBus(port, SETTINGS)
    with ReadThread(bus), pytest.raises(BusError, match="refused"):
        bus.set_termination(True)
    assert bus.send_problem == ""


def test_a_frame_that_was_not_sent_is_not_mistaken_for_a_refused_termination():
    port = FakePort(refuse=b"t1230")
    bus = SlcanBus(port, SETTINGS)
    bus.send(Frame(0, 0x123, b"", 0))
    with ReadThread(bus):
        bus.set_termination(True)
    assert "acknowledges" in bus.send_problem


@pytest.mark.parametrize("refuse", [None, b"term1"])
def test_the_termination_can_be_switched_without_opening_the_channel(monkeypatch, refuse):
    port = FakePort(refuse=refuse)
    monkeypatch.setattr(slcan, "_open_port", lambda name: port)
    with pytest.raises(BusError, match="refused") if refuse else nullcontext():
        slcan.set_termination("COM5", True)
    assert port.commands == [b"", b"C", b"V", b"term1", b"V", b"C"]
    assert port.is_closed


def test_update_mode_is_only_asked_of_the_adapter(monkeypatch):
    port = FakePort(is_silent=True)
    monkeypatch.setattr(slcan, "_open_port", lambda name: port)
    with pytest.raises(BusError, match="No answer"):
        slcan.restart_in_update_mode("COM5")
    assert b"boot" not in port.commands


def test_an_adapter_with_older_firmware_refuses_update_mode(monkeypatch):
    port = FakePort(refuse=b"boot")
    monkeypatch.setattr(slcan, "_open_port", lambda name: port)
    with pytest.raises(BusError, match="BOOT0"):
        slcan.restart_in_update_mode("COM5")
