"""Kvaser and PEAK adapters, through python-can and the manufacturer's driver.

python-can hides some refusals: these are checked here, so that the bus really has the settings
the user chose.
"""

import contextlib
import ctypes
import logging
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

import can

from can_monitor.buses.bus import BusError, BusSettings, Mode, SendError
from can_monitor.core.frame import Frame

KVASER = "kvaser"
PEAK = "pcan"
READ_TIMEOUT_S = 0.05
MAX_FRAMES_PER_READ = 2_000
MAX_CLOCK_ERROR_S = 1.0
# A frame reaches a working bus within milliseconds, even a busy one.
ACKNOWLEDGE_TIMEOUT_S = 0.5
SEND_PROBLEM_S = 2.0
SAMPLE_POINT_PERCENT = 80
FD_CLOCK_HZ = 80_000_000
# CAN FD controllers can't divide their clock down to the slowest bitrates.
MIN_FD_BITRATE = 50_000
# python-can's keys are rounded. PEAK's driver would get 500 kbit/s for a key it doesn't have.
PREDEFINED_BITRATES = {83_333: 83_000}
# Kvaser has no predefined 20 kbit/s: 1 + 15 + 4 quanta, sampled at 80 %. Not a can.BitTiming,
# which gave half the bitrate with python-can 4.7.
KVASER_SEGMENTS = {20_000: {"tseg1": 15, "tseg2": 4, "sjw": 1, "no_samp": 1}}

# From Kvaser's canlib.h.
CHANNELDATA_CHANNEL_CAP = 1
CAP_VIRTUAL = 0x0001_0000
CAP_CAN_FD = 0x0008_0000
CAP_SILENT_MODE = 0x0020_0000
OPEN_ACCEPT_VIRTUAL = 0x0020
OPEN_NO_INIT_ACCESS = 0x0100
OPEN_CAN_FD = 0x0400

# python-can logs a warning when a driver isn't installed, which is normal here.
logging.getLogger("can").setLevel(logging.ERROR)


@dataclass(frozen=True)
class VendorAdapter:
    interface: str
    channel: int | str
    label: str
    supports_fd: bool
    modes: tuple[Mode, ...]
    is_virtual: bool = False
    """A channel between programs on this PC, without hardware."""


def list_vendor_adapters() -> list[VendorAdapter]:
    """The connected adapters. Empty for a manufacturer whose driver isn't installed."""
    canlib = _load_canlib()
    if canlib:
        # Kvaser's driver only sees adapters plugged in since it started when asked to look again.
        canlib.canEnumHardwareEx(ctypes.byref(ctypes.c_int()))
    adapters = []
    for found in can.detect_available_configs([KVASER, PEAK]):
        if found["interface"] == KVASER:
            capabilities = _kvaser_capabilities(canlib, found["channel"])
            can_be_silent = bool(capabilities & CAP_SILENT_MODE)
            serial = f", S/N {found['serial']}" if found["serial"] else ""
            adapters.append(
                VendorAdapter(
                    KVASER,
                    found["channel"],
                    f"{found['device_name']} (channel {found['dongle_channel']}{serial})",
                    bool(capabilities & CAP_CAN_FD),
                    (Mode.LISTEN_ONLY, Mode.NORMAL) if can_be_silent else (Mode.NORMAL,),
                    bool(capabilities & CAP_VIRTUAL),
                )
            )
        else:
            name = found.get("device_name") or "PEAK adapter"
            adapters.append(
                VendorAdapter(
                    PEAK,
                    found["channel"],
                    f"{name} ({found['channel']})",
                    found["supports_fd"],
                    (Mode.LISTEN_ONLY, Mode.NORMAL),
                )
            )
    return adapters


class VendorBus:
    """A python-can bus. To send, it must give back the frames that reached the bus."""

    health = None

    def __init__(
        self,
        bus: can.BusABC,
        can_send: bool = False,
        is_fd: bool = False,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.can_send = can_send
        self.can_send_fd = is_fd
        self._send_lock = threading.Lock()
        # When each frame that hasn't reached the bus yet was handed to the driver.
        self._unconfirmed_s: deque[float] = deque()
        self._gave_up_s: float | None = None
        self._bus = bus
        self._clock = clock
        self._clock_offset_s = 0.0
        self.malformed_count = 0

    def read(self) -> list[Frame]:
        frames: list[Frame] = []
        timeout_s = READ_TIMEOUT_S
        try:
            for _ in range(MAX_FRAMES_PER_READ):
                message = self._bus.recv(timeout_s)
                if message is None:
                    break
                timeout_s = 0
                if message.is_error_frame:
                    self.malformed_count += 1
                elif not message.is_rx:
                    self._confirm()
                    frames.append(self._to_frame(message))
                else:
                    frames.append(self._to_frame(message))
        except can.CanError as error:
            raise BusError(f"The adapter stopped: {error}") from error
        self._give_up_on_old_frames()
        return frames

    @property
    def unconfirmed_count(self) -> int:
        return len(self._unconfirmed_s)

    @property
    def send_problem(self) -> str:
        if self._gave_up_s is None or time.monotonic() - self._gave_up_s > SEND_PROBLEM_S:
            return ""
        return "Frames don't reach the bus. No other device acknowledges, or the bitrate is wrong."

    def send(self, frame: Frame) -> None:
        if not self.can_send:
            raise SendError("Listen only never sends.")
        if frame.is_fd and not self.can_send_fd:
            raise SendError("This connection can't send CAN FD frames.")
        message = can.Message(
            arbitration_id=frame.can_id,
            data=None if frame.is_remote else frame.data,
            dlc=frame.length,
            is_extended_id=frame.is_extended,
            is_remote_frame=frame.is_remote,
            is_fd=frame.is_fd,
            bitrate_switch=frame.has_bit_rate_switch,
        )
        with self._send_lock:
            self._unconfirmed_s.append(time.monotonic())
            try:
                self._bus.send(message)
            except can.CanError as error:
                self._unconfirmed_s.pop()
                raise SendError(f"The adapter refused the frame: {error}") from error

    def _confirm(self) -> None:
        with self._send_lock:
            if self._unconfirmed_s:
                self._unconfirmed_s.popleft()
        self._gave_up_s = None

    def _give_up_on_old_frames(self) -> None:
        """Empties the driver's queue when nothing gets through. Otherwise it would all go out
        at once, long after it was asked for, when a device finally answers."""
        with self._send_lock:
            now_s = time.monotonic()
            if self._unconfirmed_s and now_s - self._unconfirmed_s[0] > ACKNOWLEDGE_TIMEOUT_S:
                self._empty_queue()
                self._gave_up_s = now_s

    def _empty_queue(self) -> None:
        self._unconfirmed_s.clear()
        with contextlib.suppress(can.CanError):
            try:
                self._bus.flush_tx_buffer()
            except NotImplementedError:
                self._bus.reset()  # PEAK's way, which also drops received frames not yet read.

    def close(self) -> None:
        if self.can_send and self._unconfirmed_s:
            self._empty_queue()
        # When already unplugged, there is nothing left to close on the bus.
        with contextlib.suppress(can.CanError):
            self._bus.shutdown()

    def _to_frame(self, message: can.Message) -> Frame:
        return Frame(
            time_s=self._unix_time_s(message.timestamp),
            can_id=message.arbitration_id,
            data=b"" if message.is_remote_frame else bytes(message.data),
            length=message.dlc,
            is_extended=message.is_extended_id,
            is_remote=message.is_remote_frame,
            is_fd=message.is_fd,
            has_bit_rate_switch=message.bitrate_switch,
            is_sent=not message.is_rx,
        )

    def _unix_time_s(self, adapter_time_s: float) -> float:
        """The adapter's clock spaces frames precisely, but it drifts, and Kvaser's starts over
        after 12 hours: follow it until it is clearly off."""
        now_s = self._clock()
        if abs(adapter_time_s + self._clock_offset_s - now_s) > MAX_CLOCK_ERROR_S:
            self._clock_offset_s = now_s - adapter_time_s
        return adapter_time_s + self._clock_offset_s


def open_vendor_bus(adapter: VendorAdapter, settings: BusSettings) -> VendorBus:
    if settings.mode not in adapter.modes:
        raise BusError(
            f"This adapter has no {settings.mode.value.lower()} mode. "
            f"It supports: {', '.join(mode.value for mode in adapter.modes)}."
        )
    options = _bitrate_options(adapter, settings)
    can_send = settings.mode is not Mode.LISTEN_ONLY
    is_fd = isinstance(options.get("timing"), can.BitTimingFd)
    try:
        bus = can.Bus(
            interface=adapter.interface,
            channel=adapter.channel,
            listen_only=not can_send,
            receive_own_messages=can_send,
            **options,
        )
    except (can.CanError, ValueError, OSError) as error:
        raise BusError(
            f"{adapter.label} can't be opened. It may be unplugged, or another program may be "
            f"using it with other settings. The driver says: {error}"
        ) from error
    opened = VendorBus(bus, can_send, is_fd)
    if adapter.interface == KVASER:
        actual = _kvaser_bitrate(adapter.channel, is_fd)
        # 1 %: the driver may round, as it does for 83.333 kbit/s.
        if actual is None or abs(actual - settings.bitrate) > settings.bitrate / 100:
            opened.close()
            found = "an unknown bitrate" if actual is None else f"{actual / 1000:g} kbit/s"
            raise BusError(
                f"The channel is at {found}, not {settings.bitrate / 1000:g} kbit/s: another "
                "program is probably using it. Choose the same bitrate or close that program."
            )
    return opened


def _bitrate_options(adapter: VendorAdapter, settings: BusSettings) -> dict:
    if adapter.supports_fd and settings.bitrate >= MIN_FD_BITRATE:
        try:
            timing = can.BitTimingFd.from_sample_point(
                FD_CLOCK_HZ,
                settings.bitrate,
                SAMPLE_POINT_PERCENT,
                settings.data_bitrate,
                SAMPLE_POINT_PERCENT,
            )
        except ValueError as error:
            raise BusError(
                f"This adapter can't combine {settings.bitrate / 1000:g} kbit/s with FD data at "
                f"{settings.data_bitrate / 1e6:g} Mbit/s. Choose a slower FD data rate."
            ) from error
        return {"timing": timing}
    if adapter.interface == KVASER and settings.bitrate in KVASER_SEGMENTS:
        return {"bitrate": settings.bitrate, **KVASER_SEGMENTS[settings.bitrate]}
    return {"bitrate": PREDEFINED_BITRATES.get(settings.bitrate, settings.bitrate)}


def _load_canlib() -> ctypes.CDLL | None:
    """Kvaser's driver, for what python-can doesn't offer. The library is the one python-can
    already loaded and initialized."""
    try:
        if sys.platform == "win32":
            return ctypes.WinDLL("canlib32")
        return ctypes.CDLL("libcanlib.so")
    except OSError:
        return None


def _kvaser_capabilities(canlib: ctypes.CDLL, channel: int) -> int:
    value = ctypes.c_uint32()
    status = canlib.canGetChannelData(
        channel, CHANNELDATA_CHANNEL_CAP, ctypes.byref(value), ctypes.c_size_t(4)
    )
    return value.value if status == 0 else 0


def _kvaser_bitrate(channel: int, is_fd: bool) -> int | None:
    """The bitrate the channel really has: when another program controls the channel, the driver
    ignores the requested one without an error."""
    canlib = _load_canlib()
    flags = OPEN_ACCEPT_VIRTUAL | OPEN_NO_INIT_ACCESS | (OPEN_CAN_FD if is_fd else 0)
    handle = canlib.canOpenChannel(channel, flags)
    if handle < 0:
        return None
    try:
        bitrate = ctypes.c_long()
        others = [ctypes.c_uint() for _ in range(5)]
        status = canlib.canGetBusParams(
            handle, ctypes.byref(bitrate), *(ctypes.byref(other) for other in others)
        )
        return bitrate.value if status == 0 else None
    finally:
        canlib.canClose(handle)
