"""The USB adapter: SLCAN text over a virtual serial port.

The contract is Firmware/app/slcan.h in the CAN-USB-adapter repository. python-can is not used
because it ignores the adapter's error replies, so a refused bitrate would go unnoticed.
"""

import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from enum import Enum, auto
from typing import NamedTuple, Protocol

import serial
from serial.tools import list_ports

from can_monitor.buses.bus import (
    BusError,
    BusHealth,
    BusSettings,
    BusState,
    LineError,
    Mode,
    SendError,
)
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
MAX_LINE_BYTES = 143
# The adapter reports each frame it gives up on: without a new report, sending works again.
SEND_PROBLEM_S = 2.0
STATUS_PERIOD_S = 0.5
# A bus-off can last only milliseconds: what was wrong stays shown for this long.
STATUS_HOLD_S = 2.0
STATUS_BYTES = 11
# Long enough for a refusal to arrive.
RESTART_TIMEOUT_S = 0.5
NO_TERMINATION = "The adapter refused. Its firmware may be too old to switch the termination."
NO_UPDATE_MODE = (
    "The adapter refused. Its firmware may be too old to restart in update mode: hold its BOOT0 "
    "button while plugging it in, then try again."
)

FD_LENGTHS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)
TIMESTAMP_DIGITS = 4
TIMESTAMP_PERIOD_MS = 60_000
# More than the adapter's crystal and the PC's clock drift apart, too little to show between frames.
MAX_CLOCK_CORRECTION = 200e-6
# A shorter difference can be a PC too busy to read.
MAX_CLOCK_ERROR_S = 5.0
HEX_DIGITS = frozenset(b"0123456789ABCDEFabcdef")
# The order in which autodetection tries them: the most used first.
DETECT_BITRATES = (
    500_000,
    250_000,
    1_000_000,
    125_000,
    100_000,
    50_000,
    83_333,
    20_000,
    10_000,
)
# How long it listens at each: a quick pass, then one long enough for messages sent once a second.
DETECT_LISTEN_S = (0.3, 1.1)


class Port(Protocol):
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


def adapter_port_names() -> set[str]:
    return {p.device for p in list_ports.comports() if (p.vid, p.pid) == ADAPTER_USB_ID}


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


def split_timestamp(line: bytes) -> tuple[bytes, int | None]:
    """The line without its timestamp, and the timestamp in ms. None if it has no valid one."""
    digits = line[-TIMESTAMP_DIGITS:]
    if len(digits) == TIMESTAMP_DIGITS and HEX_DIGITS.issuperset(digits):
        timestamp_ms = int(digits, 16)
        if timestamp_ms < TIMESTAMP_PERIOD_MS:
            return line[:-TIMESTAMP_DIGITS], timestamp_ms
    return line, None


def parse_status(line: bytes) -> BusHealth | None:
    """Reads the answer to E, given without its '\\r'. None if it is damaged."""
    if len(line) != STATUS_BYTES or line[:1] != b"E" or not HEX_DIGITS.issuperset(line[1:]):
        return None
    try:
        state, error = BusState(int(line[1:2], 16)), LineError(int(line[2:3], 16))
    except ValueError:
        return None
    return BusHealth(state, error, int(line[3:5], 16), int(line[5:7], 16), int(line[7:], 16))


class AdapterClock:
    """Turns the adapter's timestamps, which start over every minute, into Unix time.

    They space frames without the USB delays. The offset to the PC's clock is corrected so slowly
    that the spacing stays right and time never goes back."""

    def __init__(self) -> None:
        self._offset_s: float | None = None
        self._last_adapter_s = 0.0

    def unix_time_s(self, timestamp_ms: int, read_time_s: float) -> float:
        adapter_s = timestamp_ms / 1000
        if self._offset_s is None:
            self._offset_s = read_time_s - adapter_s
        else:
            period_s = TIMESTAMP_PERIOD_MS / 1000
            # The PC's clock tells how many minutes went by, even after a long silence.
            minutes = round((read_time_s - self._offset_s - adapter_s) / period_s)
            adapter_s += minutes * period_s
            error_s = read_time_s - self._offset_s - adapter_s
            if abs(error_s) > MAX_CLOCK_ERROR_S:  # The PC's clock was changed.
                self._offset_s += error_s
            else:
                limit_s = max(0.0, adapter_s - self._last_adapter_s) * MAX_CLOCK_CORRECTION
                self._offset_s += max(-limit_s, min(limit_s, error_s))
        self._last_adapter_s = adapter_s
        return adapter_s + self._offset_s


class _Link:
    def __init__(self, port: Port, clock: Callable[[], float] = time.time) -> None:
        self._port = port
        self._clock = clock
        self._partial_line = b""
        # Two threads may write: the one that sends frames and the one that changes a setting.
        self._write_lock = threading.Lock()
        self.read_time_s = clock()
        self.overlong_count = 0

    def identify(self) -> None:
        """Closes the channel and checks that this is the adapter. Raises BusError."""
        # The empty line ends whatever another program left half-written. Old frames must be
        # read out before asking anything: the adapter drops a reply it has no room for.
        self.write("\rC")
        deadline_s = time.monotonic() + REPLY_TIMEOUT_S
        while self._receive() and time.monotonic() < deadline_s:
            pass
        self._partial_line = b""
        self.write("V")
        self.wait_for_version(lambda line: None)

    def wait_for_version(self, take_line: Callable[[bytes], None]) -> bool:
        """Waits for the answer to V, which comes after the answers to the commands before it.
        True if the adapter reported an error meanwhile."""
        has_error = False
        deadline_s = time.monotonic() + REPLY_TIMEOUT_S
        while time.monotonic() < deadline_s:
            has_version = False
            for line in self.read_lines():
                if line == b"\a":
                    has_error = True
                elif line.startswith(b"V"):
                    has_version = True
                else:
                    take_line(line)
            if has_version:
                return has_error
        raise BusError("No answer. Check that this port is the CAN adapter.")

    def read_lines(self) -> list[bytes]:
        # An error reply is a lone '\a' without '\r'; make it a line of its own.
        text = self._partial_line + self._receive().replace(b"\a", b"\a\r")
        *lines, self._partial_line = text.split(b"\r")
        if len(self._partial_line) > MAX_LINE_BYTES:
            self._partial_line = b""
            self.overlong_count += 1
        return lines

    def write(self, text: str) -> None:
        try:
            with self._write_lock:
                self._port.write(f"{text}\r".encode("ascii"))
        except (OSError, serial.SerialException) as error:
            raise BusError("The adapter does not accept commands.") from error

    def close(self) -> None:
        try:
            self.write("C")
        except BusError:
            pass  # Already unplugged: there is nothing left to close on the bus.
        finally:
            self._port.close()

    def _receive(self) -> bytes:
        try:
            data = self._port.read(1)
            if data:
                data += self._port.read(self._port.in_waiting)
        except (OSError, serial.SerialException) as error:
            raise BusError("The connection to the adapter was lost.") from error
        self.read_time_s = self._clock()
        return data


class _TerminationAnswer:
    """The adapter only answers an error, and gives up on frames with the same one. An error
    between the answers to two V can only be about the command between them."""

    def __init__(self) -> None:
        self.is_refused = False
        self.is_complete = threading.Event()
        self._version_count = 0

    def take(self, line: bytes) -> bool:
        if line == b"\a" and self._version_count == 1:
            self.is_refused = True
            return True
        if line.startswith(b"V"):
            self._version_count += 1
            if self._version_count == 2:
                self.is_complete.set()
            return True
        return False


class SlcanBus:
    def __init__(
        self, port: Port, settings: BusSettings, clock: Callable[[], float] = time.time
    ) -> None:
        self._link = _Link(port, clock)
        self._clock = clock
        self._pending: list[Frame] = []
        self._sent: deque[Frame] = deque()
        self._refused_s: float | None = None
        self._answer: _TerminationAnswer | None = None
        self._mode = settings.mode
        self._adapter_clock: AdapterClock | None = None
        self.can_send = settings.mode is not Mode.LISTEN_ONLY
        self._damaged_count = 0
        self.health: BusHealth | None = None
        self._recent: deque[tuple[float, BusHealth]] = deque()
        self._closing = threading.Event()
        self._status_thread: threading.Thread | None = None
        try:
            self._start(settings)
        except BaseException:
            self.close()
            raise

    @property
    def malformed_count(self) -> int:
        return self._damaged_count + self._link.overlong_count

    def read(self) -> list[Frame]:
        frames, self._pending = self._pending, []
        for line in self._link.read_lines():
            answer = self._answer
            if answer and answer.take(line):
                continue
            if line == b"\a":
                self._refused_s = time.monotonic()
            elif not line.startswith(b"V"):
                self._take_line(line, frames)
        frames += [self._sent.popleft() for _ in range(len(self._sent))]
        return frames

    # Not known, but writing to the adapter waits when the bus is behind.
    unconfirmed_count = 0
    can_send_fd = True

    @property
    def send_problem(self) -> str:
        if self._refused_s is None or time.monotonic() - self._refused_s > SEND_PROBLEM_S:
            return ""
        return "The adapter can't send. No other device acknowledges, or the bitrate is wrong."

    def send(self, frame: Frame) -> None:
        if not self.can_send:
            raise SendError("Listen only never sends.")
        try:
            self._link.write(format_frame(frame))
        except BusError as error:
            raise SendError(str(error)) from error
        # In loopback, the adapter itself gives it back.
        if self._mode is not Mode.LOOPBACK:
            self._sent.append(frame._replace(time_s=self._clock(), is_sent=True))

    def set_termination(self, is_enabled: bool) -> None:
        """Waits for the answer, which another thread must read meanwhile. Raises BusError."""
        answer = self._answer = _TerminationAnswer()
        try:
            self._link.write(f"V\r{_termination_command(is_enabled)}\rV")
            if not answer.is_complete.wait(REPLY_TIMEOUT_S):
                raise BusError("The adapter did not answer.")
        finally:
            self._answer = None
        if answer.is_refused:
            raise BusError(NO_TERMINATION)

    def close(self) -> None:
        self._closing.set()
        if self._status_thread:
            self._status_thread.join()
        self._link.close()

    def _start(self, settings: BusSettings) -> None:
        self._link.identify()
        # Older firmware refuses: its frames get the time the PC read them.
        self._link.write("Z1\rV")
        if not self._link.wait_for_version(lambda line: None):
            self._adapter_clock = AdapterClock()
        self._link.write(
            f"{BITRATE_COMMANDS[settings.bitrate]}\r"
            f"{DATA_BITRATE_COMMANDS[settings.data_bitrate]}\r"
            f"{OPEN_COMMANDS[settings.mode]}\rV"
        )
        if self._link.wait_for_version(lambda line: self._take_line(line, self._pending)):
            raise BusError("The adapter refused these settings.")
        # Asked on its own: older firmware refuses with the same answer as for a wrong setting.
        self._link.write("E\rV")
        if not self._link.wait_for_version(lambda line: self._take_line(line, self._pending)):
            self._status_thread = threading.Thread(
                target=self._ask_status, name="can-status", daemon=True
            )
            self._status_thread.start()

    def _ask_status(self) -> None:
        """On its own thread: a write can wait for the bus, and reading must go on meanwhile."""
        while not self._closing.wait(STATUS_PERIOD_S):
            # When the connection is lost, read() says so.
            with suppress(BusError):
                self._link.write("E")

    def _take_line(self, line: bytes, frames: list[Frame]) -> None:
        if line.startswith(b"E"):
            self._take_status(line)
        else:
            self._take_frame(line, frames)

    def _take_status(self, line: bytes) -> None:
        latest = parse_status(line)
        if latest is None:
            self._damaged_count += 1
            return
        now_s = time.monotonic()
        self._recent.append((now_s, latest))
        while now_s - self._recent[0][0] > STATUS_HOLD_S:
            self._recent.popleft()
        recent = [health for _, health in self._recent]
        self.health = latest._replace(
            state=max(health.state for health in recent),
            error=next((h.error for h in reversed(recent) if h.error), LineError.NONE),
        )

    def _take_frame(self, line: bytes, frames: list[Frame]) -> None:
        time_s = self._link.read_time_s
        timestamp_ms = None
        if self._adapter_clock:
            line, timestamp_ms = split_timestamp(line)
            if timestamp_ms is None:
                self._damaged_count += bool(line)
                return
        frame = parse_frame(line, time_s)
        if frame:
            if self._adapter_clock and timestamp_ms is not None:
                time_s = self._adapter_clock.unix_time_s(timestamp_ms, time_s)
                frame = frame._replace(time_s=time_s)
            frames.append(frame._replace(is_sent=self._mode is Mode.LOOPBACK))
        elif line:
            self._damaged_count += 1


def _termination_command(is_enabled: bool) -> str:
    return "term1" if is_enabled else "term0"


def set_termination(port_name: str, is_enabled: bool) -> None:
    """For an adapter that is not connected: its channel stays closed. Raises BusError."""
    link = _Link(_open_port(port_name))
    try:
        link.identify()
        link.write(f"{_termination_command(is_enabled)}\rV")
        if link.wait_for_version(lambda line: None):
            raise BusError(NO_TERMINATION)
    finally:
        link.close()


def restart_in_update_mode(port_name: str) -> None:
    """The adapter leaves this port and comes back as a USB bootloader, without its firmware
    running. Raises BusError if it refuses."""
    link = _Link(_open_port(port_name))
    try:
        link.identify()
        link.write("boot")
        deadline_s = time.monotonic() + RESTART_TIMEOUT_S
        while time.monotonic() < deadline_s:
            try:
                lines = link.read_lines()
            except BusError:
                return  # It has left the port already.
            if b"\a" in lines:
                raise BusError(NO_UPDATE_MODE)
    finally:
        link.close()


class DetectedBitrates(NamedTuple):
    bitrate: int
    data_bitrate: int | None
    """None if no FD frame with a faster data part was heard: only those show it."""


class NothingHeard(Enum):
    QUIET = auto()
    """No errors either, so there was no traffic."""
    ONLY_ERRORS = auto()
    UNKNOWN = auto()
    """The firmware is too old to tell."""


class _Heard(NamedTuple):
    frames: list[Frame]
    has_errors: bool | None
    """None if the adapter didn't tell."""


def detect_bitrates(
    port_name: str, stop: threading.Event, report: Callable[[int], None] = lambda bitrate: None
) -> DetectedBitrates | NothingHeard | None:
    """Listens at one bitrate after another, without ever driving the bus, until a frame is heard.
    None if `stop` is set. `report` gets each bitrate as it is tried. Raises BusError."""
    link = _Link(_open_port(port_name))
    has_errors: list[bool | None] = []
    try:
        for listen_s in DETECT_LISTEN_S:
            # A bus where every frame switches to 5 Mbit/s is only heard with that data bitrate.
            for data_bitrate in DATA_BITRATE_COMMANDS:
                for bitrate in DETECT_BITRATES:
                    if stop.is_set():
                        return None
                    report(bitrate)
                    heard = _listen(link, bitrate, data_bitrate, listen_s, stop)
                    if heard.frames:
                        fast = _detect_data_bitrate(link, bitrate, data_bitrate, heard.frames, stop)
                        return None if stop.is_set() else DetectedBitrates(bitrate, fast)
                    has_errors.append(heard.has_errors)
            # Traffic at any other bitrate gives errors: without one, listening longer is no use.
            if all(errors is False for errors in has_errors):
                return NothingHeard.QUIET
        return NothingHeard.ONLY_ERRORS if any(has_errors) else NothingHeard.UNKNOWN
    finally:
        link.close()


def _detect_data_bitrate(
    link: _Link, bitrate: int, first: int, heard: list[Frame], stop: threading.Event
) -> int | None:
    if any(frame.has_bit_rate_switch for frame in heard):
        return first
    for data_bitrate in sorted(DATA_BITRATE_COMMANDS, key=lambda rate: rate != first):
        if _listen(link, bitrate, data_bitrate, DETECT_LISTEN_S[-1], stop, True).frames:
            return data_bitrate
    return None


def _listen(
    link: _Link,
    bitrate: int,
    data_bitrate: int,
    listen_s: float,
    stop: threading.Event,
    only_fast: bool = False,
) -> _Heard:
    """Opens in listen-only mode and returns as soon as there is a frame, or with `only_fast` a
    frame that switches bitrate."""
    heard: list[Frame] = []
    health: BusHealth | None = None

    def take(line: bytes) -> None:
        nonlocal health
        health = parse_status(line) or health
        frame = parse_frame(line, 0.0)
        if frame and (frame.has_bit_rate_switch or not only_fast):
            heard.append(frame)

    link.identify()  # Closes the channel and reads out what it had received.
    link.write(
        f"{BITRATE_COMMANDS[bitrate]}\r{DATA_BITRATE_COMMANDS[data_bitrate]}\r"
        f"{OPEN_COMMANDS[Mode.LISTEN_ONLY]}\rV"
    )
    if link.wait_for_version(take):
        raise BusError("The adapter refused to listen.")
    deadline_s = time.monotonic() + listen_s
    while not heard and not stop.is_set() and time.monotonic() < deadline_s:
        for line in link.read_lines():
            take(line)
    if not heard:
        link.write("E\rV")
        link.wait_for_version(take)
    return _Heard(heard, None if health is None else health.error is not LineError.NONE)


def open_slcan_bus(port_name: str, settings: BusSettings) -> SlcanBus:
    return SlcanBus(_open_port(port_name), settings)


def _open_port(port_name: str) -> serial.Serial:
    try:
        port = serial.Serial(port_name, timeout=READ_TIMEOUT_S, write_timeout=WRITE_TIMEOUT_S)
        if sys.platform == "win32":
            port.set_buffer_size(rx_size=RECEIVE_BUFFER_BYTES)
    except (OSError, serial.SerialException) as error:
        raise BusError(
            f"{port_name} can't be opened. It may be unplugged or used by another program."
        ) from error
    return port
