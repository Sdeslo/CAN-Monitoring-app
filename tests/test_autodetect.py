import threading

import pytest
from test_slcan import FakePort
from test_window import wait_until, window  # noqa: F401

from can_monitor.buses import slcan
from can_monitor.buses.slcan import DetectedBitrates, NothingHeard, detect_bitrates
from can_monitor.ui import autodetect

CLASSIC = b"t1231AA\r"
FD_FAST = b"b1231AA\r"


class BusPort(FakePort):
    """An adapter on a bus: a frame is only heard with the bitrates it was sent with."""

    def __init__(self, bitrate: str, data_bitrate: str = "Y2", frames: bytes = CLASSIC, **kwargs):
        super().__init__(**kwargs)
        self._bitrate = bitrate.encode()
        self._data_bitrate = data_bitrate.encode()
        self._bus_frames = frames.split(b"\r")[:-1]
        self._chosen: dict[bytes, bytes] = {}

    def write(self, data: bytes) -> None:
        for command in data.split(b"\r")[:-1]:
            self._chosen[command[:1]] = command
            if command == b"L" and self._chosen.get(b"S") == self._bitrate:
                is_data_right = self._chosen.get(b"Y") == self._data_bitrate
                for frame in self._bus_frames:
                    if is_data_right or not frame.startswith(b"b"):
                        self.incoming += frame + b"\r"
        super().write(data)


@pytest.fixture(autouse=True)
def short_listening(monkeypatch):
    monkeypatch.setattr(slcan, "DETECT_LISTEN_S", (0.002,))


def detect(monkeypatch, port, stop=None):
    monkeypatch.setattr(slcan, "_open_port", lambda name: port)
    return detect_bitrates("COM5", stop or threading.Event())


@pytest.mark.parametrize(
    ("port", "expected"),
    [
        (BusPort("S5"), DetectedBitrates(250_000, None)),
        (BusPort("S6", "Y5", FD_FAST), DetectedBitrates(500_000, 5_000_000)),
        (BusPort("S6", "Y2", FD_FAST), DetectedBitrates(500_000, 2_000_000)),
        # The classic frame is heard first, and says nothing about the data bitrate.
        (BusPort("S8", "Y5", CLASSIC + FD_FAST), DetectedBitrates(1_000_000, 5_000_000)),
    ],
)
def test_the_bitrates_of_the_bus_are_found(monkeypatch, port, expected):
    assert detect(monkeypatch, port) == expected
    assert port.is_closed
    assert port.commands[-1] == b"C"


def test_detection_never_drives_the_bus(monkeypatch):
    port = BusPort("none")

    assert detect(monkeypatch, port) is NothingHeard.UNKNOWN

    opening = {command for command in port.commands if command[:1] in (b"O", b"M", b"t", b"b")}
    assert opening == set()
    assert {command for command in port.commands if command[:1] == b"S"} == {
        command.encode() for command in slcan.BITRATE_COMMANDS.values()
    }


def test_a_bus_without_errors_is_quiet_after_the_quick_pass(monkeypatch):
    monkeypatch.setattr(slcan, "DETECT_LISTEN_S", (0.002, 0.003))
    port = BusPort("none", status=b"E0000000000\r")

    assert detect(monkeypatch, port) is NothingHeard.QUIET
    assert port.commands.count(b"L") == 2 * len(slcan.BITRATE_COMMANDS)


def test_a_bus_with_errors_is_listened_to_longer(monkeypatch):
    monkeypatch.setattr(slcan, "DETECT_LISTEN_S", (0.002, 0.003))
    port = BusPort("none", status=b"E0100050000\r")

    assert detect(monkeypatch, port) is NothingHeard.ONLY_ERRORS
    assert port.commands.count(b"L") == 4 * len(slcan.BITRATE_COMMANDS)


def test_detection_can_be_stopped(monkeypatch):
    port = BusPort("S6")
    stop = threading.Event()
    stop.set()

    assert detect(monkeypatch, port, stop) is None
    assert b"L" not in port.commands


def choose_our_adapter(window, monkeypatch, result):  # noqa: F811
    monkeypatch.setattr(autodetect, "detect_bitrates", lambda *_: result)
    window._port.insertItem(0, "Our adapter", "COM5")
    window._port.setCurrentIndex(0)


@pytest.mark.parametrize(
    ("found", "bitrate", "data_bitrate", "message"),
    [
        (DetectedBitrates(250_000, 5_000_000), 250_000, 5_000_000, "Found 250 kbit/s"),
        (DetectedBitrates(125_000, None), 125_000, 2_000_000, "FD data stays at 2 Mbit/s"),
        (NothingHeard.UNKNOWN, 500_000, 2_000_000, "No frames heard"),
        (NothingHeard.QUIET, 500_000, 2_000_000, "The bus is quiet"),
        (NothingHeard.ONLY_ERRORS, 500_000, 2_000_000, "Something is on the bus"),
    ],
)
def test_the_button_fills_in_what_was_found(
    window,  # noqa: F811
    monkeypatch,
    found,
    bitrate,
    data_bitrate,
    message,
):
    choose_our_adapter(window, monkeypatch, found)

    window._autodetect.click()
    assert not window._connect.isEnabled()
    wait_until(lambda: window._connect.isEnabled())

    assert window._bitrate.currentData() == bitrate
    assert window._data_bitrate.currentData() == data_bitrate
    assert message in window._state_label.text()
    assert window._autodetect.text() == "Autodetect"


def test_only_our_adapter_can_be_autodetected(window):  # noqa: F811
    window._port.setCurrentIndex(window._port.findData("simulated"))
    assert not window._autodetect.isEnabled()
