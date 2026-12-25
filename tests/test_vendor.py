"""Kvaser tests run on the driver's virtual channels, and are skipped where it isn't installed."""

import time

import can
import pytest

from can_monitor.buses import vendor
from can_monitor.buses.bus import BusError, BusSettings, Mode, SendError
from can_monitor.buses.slcan import BITRATE_COMMANDS
from can_monitor.buses.vendor import KVASER, PEAK, VendorAdapter, VendorBus, open_vendor_bus
from can_monitor.core.frame import Frame

VIRTUAL = [a for a in vendor.list_vendor_adapters() if a.is_virtual]
needs_kvaser = pytest.mark.skipif(len(VIRTUAL) < 2, reason="Kvaser's driver isn't installed.")
SETTINGS = BusSettings(500_000, 2_000_000, Mode.NORMAL)
MESSAGES = [
    can.Message(arbitration_id=0x123, data=[1, 2, 3], is_extended_id=False),
    can.Message(arbitration_id=0x123, data=bytes(8), is_extended_id=True),
    can.Message(arbitration_id=0x7DF, dlc=4, is_remote_frame=True, is_extended_id=False),
    can.Message(
        arbitration_id=0x400,
        data=bytes(range(48)),
        dlc=48,
        is_extended_id=False,
        is_fd=True,
        bitrate_switch=True,
    ),
]


def read_all(bus: VendorBus, count: int) -> list:
    frames = []
    deadline_s = time.monotonic() + 2
    while len(frames) < count and time.monotonic() < deadline_s:
        frames += bus.read()
    return frames


def check_frames(frames: list) -> None:
    assert [(f.can_id, f.is_extended, f.is_remote, f.is_fd, f.length) for f in frames] == [
        (0x123, False, False, False, 3),
        (0x123, True, False, False, 8),
        (0x7DF, False, True, False, 4),
        (0x400, False, False, True, 48),
    ]
    assert [f.data for f in frames] == [b"\1\2\3", bytes(8), b"", bytes(range(48))]
    assert frames[3].has_bit_rate_switch
    assert all(abs(f.time_s - time.time()) < 5 for f in frames)


def test_every_kind_of_frame_is_read_and_error_frames_are_counted():
    sender = can.Bus(interface="virtual", channel="t", protocol=can.CanProtocol.CAN_FD)
    bus = VendorBus(can.Bus(interface="virtual", channel="t", protocol=can.CanProtocol.CAN_FD))
    for message in [*MESSAGES, can.Message(is_error_frame=True)]:
        sender.send(message)
    check_frames(read_all(bus, 4))
    assert bus.malformed_count == 1
    bus.close()
    sender.shutdown()


def test_frame_times_follow_the_adapter_and_survive_its_clock_starting_over():
    class Adapter:
        times_s = [100.0, 100.5, 0.25]

        def recv(self, timeout):
            return can.Message(timestamp=self.times_s.pop(0)) if self.times_s else None

    now_s = iter([5000.0, 5000.6, 5020.0])
    frames = VendorBus(Adapter(), clock=lambda: next(now_s)).read()
    assert [f.time_s for f in frames] == [5000.0, 5000.5, 5020.0]


def test_a_mode_the_adapter_lacks_is_refused_rather_than_replaced(monkeypatch):
    monkeypatch.setattr(can, "Bus", lambda **options: pytest.fail("The adapter was opened."))
    adapter = VendorAdapter(KVASER, 0, "Leaf", False, (Mode.NORMAL,))
    with pytest.raises(BusError, match="no listen only mode"):
        open_vendor_bus(adapter, BusSettings(500_000, 2_000_000, Mode.LISTEN_ONLY))


def test_peak_gets_a_bitrate_it_knows_and_listen_only_as_chosen(monkeypatch):
    from can.interfaces.pcan.basic import PCAN_BITRATES

    opened = []
    monkeypatch.setattr(can, "Bus", lambda **options: opened.append(options))
    adapter = VendorAdapter(PEAK, "PCAN_USBBUS1", "PEAK", False, tuple(Mode)[:2])
    for bitrate in BITRATE_COMMANDS:
        open_vendor_bus(adapter, BusSettings(bitrate, 2_000_000, Mode.LISTEN_ONLY))
    # An unknown bitrate would silently become 500 kbit/s.
    assert all(options["bitrate"] in PCAN_BITRATES for options in opened)
    assert all(options["listen_only"] is True for options in opened)
    assert not any(options["receive_own_messages"] for options in opened)


@needs_kvaser
def test_kvaser_reads_frames_from_the_bus():
    bus = open_vendor_bus(VIRTUAL[0], SETTINGS)
    options = {"fd": True, "bitrate": 500_000, "data_bitrate": 2_000_000}
    sender = can.Bus(interface="kvaser", channel=VIRTUAL[1].channel, **options)
    for message in MESSAGES:
        sender.send(message)
    check_frames(read_all(bus, 4))
    sender.shutdown()
    bus.close()


@needs_kvaser
@pytest.mark.parametrize("supports_fd", [True, False])
@pytest.mark.parametrize("bitrate", BITRATE_COMMANDS)
def test_kvaser_really_gets_every_bitrate_offered(bitrate, supports_fd):
    adapter = VendorAdapter(KVASER, VIRTUAL[0].channel, "Kvaser", supports_fd, (Mode.NORMAL,))
    open_vendor_bus(adapter, BusSettings(bitrate, 2_000_000, Mode.NORMAL)).close()


@needs_kvaser
def test_kvaser_reports_that_another_program_set_a_different_bitrate():
    other = can.Bus(interface="kvaser", channel=VIRTUAL[0].channel, bitrate=250_000)
    adapter = VendorAdapter(KVASER, VIRTUAL[0].channel, "Kvaser", False, (Mode.NORMAL,))
    with pytest.raises(BusError, match="at 250 kbit/s, not 500 kbit/s"):
        open_vendor_bus(adapter, SETTINGS)
    other.shutdown()


@needs_kvaser
def test_kvaser_sends_every_kind_of_frame_and_gives_each_back_once():
    bus = open_vendor_bus(VIRTUAL[0], SETTINGS)
    other = open_vendor_bus(VIRTUAL[1], SETTINGS)
    frames = [
        Frame(0, 0x123, b"\1\2\3", 3),
        Frame(0, 0x123, bytes(8), 8, is_extended=True),
        Frame(0, 0x7DF, b"", 4, is_remote=True),
        Frame(0, 0x400, bytes(range(48)), 48, is_fd=True, has_bit_rate_switch=True),
    ]
    for frame in frames:
        bus.send(frame)
    received, own = read_all(other, 4), read_all(bus, 4)
    check_frames(received)
    check_frames(own)
    assert not any(f.is_sent for f in received) and all(f.is_sent for f in own)
    assert bus.read() == [] and bus.send_problem == ""
    bus.close()
    other.close()


def test_frames_nobody_acknowledges_are_reported_and_not_kept_for_later(monkeypatch):
    class DeafBus:
        queue = []

        def send(self, message):
            self.queue.append(message)

        def recv(self, timeout):
            return None

        def flush_tx_buffer(self):
            self.queue.clear()

    monkeypatch.setattr(vendor, "ACKNOWLEDGE_TIMEOUT_S", 0.02)
    bus = VendorBus(DeafBus(), can_send=True)
    bus.send(Frame(0, 0x123, b"", 0))
    bus.read()
    assert bus.send_problem == "" and DeafBus.queue
    time.sleep(0.1)  # Windows counts this clock in steps of 16 ms.
    bus.read()
    assert "acknowledges" in bus.send_problem and not DeafBus.queue


def test_listen_only_and_classic_connections_refuse_what_they_must_not_send():
    class Untouchable:
        def send(self, message):
            pytest.fail("The frame was sent.")

    with pytest.raises(SendError, match="Listen only"):
        VendorBus(Untouchable()).send(Frame(0, 0x123, b"", 0))
    with pytest.raises(SendError, match="CAN FD"):
        VendorBus(Untouchable(), can_send=True).send(Frame(0, 0x1, b"", 0, is_fd=True))
