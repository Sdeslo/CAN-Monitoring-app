"""The USB adapter: SLCAN text over a virtual serial port.

The contract is Firmware/app/slcan.h in the CAN-USB-adapter repository. python-can is not used
because it ignores the adapter's error replies, so a refused bitrate would go unnoticed.
"""

import sys
import time
from collections import deque
from collections.abc import Callable
from typing import Protocol

import serial
from serial.tools import list_ports

from can_monitor.buses.bus import BusError, BusSettings, Mode, SendError
from can_monitor.core.frame import Frame

# S7 (750 kbit/s) is missing because the adapter's clock can't produce it.
BITRATE_COMMANDS = {
    10_000: "S0",
    20_000: "S1",
    50_000: "S2",
    83_333: "S9",
    100_000: "S3",
    125_000: "S4",
    250_000: "S5",
    500_000: "S6",
    1_000_000: "S8",
}
DATA_BITRATE_COMMANDS = {2_000_000: "Y2", 5_000_000: "Y5"}
OPEN_COMMANDS = {Mode.LISTEN_ONLY: "L", Mode.NORMAL: "O", Mode.LOOPBACK: "M2\rO"}

ADAPTER_USB_ID = (0x0483, 0x5740)
READ_TIMEOUT_S = 0.05
WRITE_TIMEOUT_S = 1.0
REPLY_TIMEOUT_S = 1.0
RECEIVE_BUFFER_BYTES = 1 << 20
MAX_LINE_BYTES = 139
# The adapter reports each frame it gives up on: without a new report, sending works again.
SEND_PROBLEM_S = 2.0

FD_LENGTHS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)
HEX_DIGITS = frozenset(b"0123456789ABCDEFabcdef")


class Port(Protocol):
    """The part of serial.Serial used here."""

    @property
    def in_waiting(self) -> int: ...
    def read(self, size: int = 1) -> bytes: ...
    def write(self, data: bytes) -> int | None: ...
    def close(self) -> None: ...


def list_adapter_ports() -> list[tuple[str, str]]:
    """Serial ports as (name, description), the likely adapters first."""
    ports = sorted(
        list_ports.comports(), key=lambda p: ((p.vid, p.pid) != ADAPTER_USB_ID, p.device)
    )
    return [(p.device, p.description) for p in ports]


def parse_frame(line: bytes, time_s: float) -> Frame | None:
    """Reads one line, given without its '\\r'. None if it is not exactly one valid frame."""
    kind = line[:1].lower()
    if kind not in (b"t", b"r", b"d", b"b") or not HEX_DIGITS.issuperset(line[1:]):
        return None
    is_extended = line[:1].isupper()
    is_fd = kind in (b"d", b"b")
    is_remote = kind == b"r"
    data_start = 10 if is_extended else 5
    if len(line) < data_start:
        return None
    can_id = int(line[1 : data_start - 1], 16)
    dlc = int(line[data_start - 1 : data_start], 16)
    if can_id > (0x1FFF_FFFF if is_extended else 0x7FF) or (dlc > 8 and not is_fd):
        return None
    length = FD_LENGTHS[dlc]
    if len(line) != data_start + (0 if is_remote else 2 * length):
        return None
    data = bytes.fromhex(line[data_start:].decode("ascii"))
    return Frame(time_s, can_id, data, length, is_extended, is_remote, is_fd, kind == b"b")


def format_frame(frame: Frame) -> str:
    """One line, without its '\\r'. The frame must be valid."""
    kind = "r" if frame.is_remote else "t"
    if frame.is_fd:
        kind = "b" if frame.has_bit_rate_switch else "d"
    dlc = FD_LENGTHS.index(frame.length)
    head = f"{kind.upper()}{frame.can_id:08X}" if frame.is_extended else f"{kind}{frame.can_id:03X}"
    return f"{head}{dlc:X}{frame.data.hex().upper()}"


class SlcanBus:
    def __init__(
        self, port: Port, settings: BusSettings, clock: Callable[[], float] = time.time
    ) -> None:
        self._port = port
        self._clock = clock
        self._partial_line = b""
        self._read_time_s = clock()
        self._pending: list[Frame] = []
        self._sent: deque[Frame] = deque()
        self._refused_s: float | None = None
        self._mode = settings.mode
        self.can_send = settings.mode is not Mode.LISTEN_ONLY
        self.malformed_count = 0
        try:
            self._start(settings)
        except BaseException:
            self.close()
            raise

    def read(self) -> list[Frame]:
        frames, self._pending = self._pending, []
        for line in self._read_lines():
            if line == b"\a":
                self._refused_s = time.monotonic()
            else:
                self._take_frame(line, frames)
        frames += [self._sent.popleft() for _ in range(len(self._sent))]
        return frames

    # Not known, but writing to the adapter waits when the bus is behind.
    unconfirmed_count = 0

    @property
    def send_problem(self) -> str:
        if self._refused_s is None or time.monotonic() - self._refused_s > SEND_PROBLEM_S:
            return ""
        return "The adapter can't send. No other device acknowledges, or the bitrate is wrong."

    def send(self, frame: Frame) -> None:
        if not self.can_send:
            raise SendError("Listen only never sends.")
        try:
            self._write(format_frame(frame))
        except BusError as error:
            raise SendError(str(error)) from error
        # In loopback, the adapter itself gives it back.
        if self._mode is not Mode.LOOPBACK:
            self._sent.append(frame._replace(time_s=self._clock(), is_sent=True))

    def close(self) -> None:
        try:
            self._port.write(b"C\r")
        except (OSError, serial.SerialException):
            pass  # Already unplugged: there is nothing left to close on the bus.
        finally:
            self._port.close()

    def _start(self, settings: BusSettings) -> None:
        # The empty line ends whatever another program left half-written. Old frames must be
        # read out before asking anything: the adapter drops a reply it has no room for.
        self._write("\rC")
        self._discard_until_quiet()
        self._write("V")
        self._wait_for_version([])

        self._write(
            f"{BITRATE_COMMANDS[settings.bitrate]}\r"
            f"{DATA_BITRATE_COMMANDS[settings.data_bitrate]}\r"
            f"{OPEN_COMMANDS[settings.mode]}\rV"
        )
        if self._wait_for_version(self._pending):
            raise BusError("The adapter refused these settings.")

    def _discard_until_quiet(self) -> None:
        deadline_s = time.monotonic() + REPLY_TIMEOUT_S
        while self._receive() and time.monotonic() < deadline_s:
            pass
        self._partial_line = b""

    def _wait_for_version(self, frames: list[Frame]) -> bool:
        """Waits for the answer to V, which comes after the answers to the commands before it.
        True if the adapter reported an error meanwhile."""
        has_error = False
        deadline_s = time.monotonic() + REPLY_TIMEOUT_S
        while time.monotonic() < deadline_s:
            has_version = False
            for line in self._read_lines():
                if line == b"\a":
                    has_error = True
                elif line.startswith(b"V"):
                    has_version = True
                else:
                    self._take_frame(line, frames)
            if has_version:
                return has_error
        raise BusError("No answer. Check that this port is the CAN adapter.")

    def _take_frame(self, line: bytes, frames: list[Frame]) -> None:
        frame = parse_frame(line, self._read_time_s)
        if frame:
            frames.append(frame._replace(is_sent=self._mode is Mode.LOOPBACK))
        elif line:
            self.malformed_count += 1

    def _read_lines(self) -> list[bytes]:
        # An error reply is a lone '\a' without '\r'; make it a line of its own.
        text = self._partial_line + self._receive().replace(b"\a", b"\a\r")
        *lines, self._partial_line = text.split(b"\r")
        if len(self._partial_line) > MAX_LINE_BYTES:
            self._partial_line = b""
            self.malformed_count += 1
        return lines

    def _receive(self) -> bytes:
        try:
            data = self._port.read(1)
            if data:
                data += self._port.read(self._port.in_waiting)
        except (OSError, serial.SerialException) as error:
            raise BusError("The connection to the adapter was lost.") from error
        self._read_time_s = self._clock()
        return data

    def _write(self, text: str) -> None:
        try:
            self._port.write(f"{text}\r".encode("ascii"))
        except (OSError, serial.SerialException) as error:
            raise BusError("The adapter does not accept commands.") from error


def open_slcan_bus(port_name: str, settings: BusSettings) -> SlcanBus:
    try:
        port = serial.Serial(port_name, timeout=READ_TIMEOUT_S, write_timeout=WRITE_TIMEOUT_S)
        if sys.platform == "win32":
            port.set_buffer_size(rx_size=RECEIVE_BUFFER_BYTES)
    except (OSError, serial.SerialException) as error:
        raise BusError(
            f"{port_name} can't be opened. It may be unplugged or used by another program."
        ) from error
    return SlcanBus(port, settings)
