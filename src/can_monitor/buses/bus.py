"""What the rest of the app needs from a CAN adapter."""

from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import NamedTuple, Protocol

from can_monitor.core.frame import Frame


class BusError(Exception):
    """The message is shown to the user."""


class SendError(Exception):
    """One frame was not sent; the connection still works. The message is shown to the user."""


class Mode(Enum):
    LISTEN_ONLY = "Listen only"
    NORMAL = "Normal"
    LOOPBACK = "Loopback"


@dataclass(frozen=True)
class BusSettings:
    bitrate: int
    data_bitrate: int
    mode: Mode


class BusState(IntEnum):
    """What the CAN controller makes of its error counts, from best to worst."""

    OK = 0
    WARNING = 1
    PASSIVE = 2
    BUS_OFF = 3


class LineError(IntEnum):
    NONE = 0
    STUFF = 1
    FORM = 2
    NO_ACK = 3
    READ_DOMINANT = 4
    READ_RECESSIVE = 5
    CRC = 6


_DAMAGED = "Damaged frames on the bus. Check the bitrate, the wiring and the termination."
_LINE_PROBLEMS = {
    LineError.NONE: "",
    LineError.STUFF: _DAMAGED,
    LineError.FORM: _DAMAGED,
    LineError.CRC: _DAMAGED,
    LineError.NO_ACK: "No other device acknowledges the frames sent. Check that one is connected, "
    "at the same bitrate and not in listen only.",
    LineError.READ_DOMINANT: "Something else drives the bus while the adapter sends. Check that no "
    "other device sends the same ID, and the wiring.",
    # The controller also reports it while it rejoins after bus-off, whatever the cause was.
    LineError.READ_RECESSIVE: "What the adapter sends doesn't show on the bus. Check the wiring, "
    "for a short between CAN H and CAN L, and the bitrate.",
}


class BusHealth(NamedTuple):
    state: BusState
    error: LineError
    tx_errors: int
    rx_errors: int
    lost_count: int
    """Received frames the adapter had no room for, since connecting."""

    @property
    def problem(self) -> str:
        """For the user. Empty when no error was seen lately."""
        if self.state is BusState.BUS_OFF:
            return (
                "Bus off: too many errors while sending. The adapter keeps trying to rejoin. "
                "Check the bitrate and the wiring."
            )
        return _LINE_PROBLEMS[self.error]


class Bus(Protocol):
    """One thread reads, and another may send meanwhile."""

    can_send: bool
    """False in listen-only mode, which must never drive the bus."""
    can_send_fd: bool
    """CAN FD frames, when can_send is true."""

    @property
    def unconfirmed_count(self) -> int:
        """Sent frames known to be still waiting for the bus."""

    @property
    def send_problem(self) -> str:
        """Why frames accepted by send() don't reach the bus. Empty while they do."""

    def send(self, frame: Frame) -> None:
        """Hands the frame to the adapter. It comes back from read() with is_sent. Raises
        SendError."""

    @property
    def malformed_count(self) -> int:
        """Error frames, and data from the adapter that was not a valid frame."""

    @property
    def health(self) -> BusHealth | None:
        """None when the adapter doesn't tell."""

    def read(self) -> list[Frame]:
        """Waits briefly, and returns an empty list if nothing came. Raises BusError when the
        connection is lost."""

    def close(self) -> None:
        """Leaves the bus. Does not raise, so it is safe after a lost connection."""
