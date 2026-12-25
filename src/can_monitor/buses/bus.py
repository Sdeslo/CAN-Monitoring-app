"""What the rest of the app needs from a CAN adapter."""

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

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


class Bus(Protocol):
    """One thread reads, and another may send meanwhile."""

    can_send: bool
    """False in listen-only mode, which must never drive the bus."""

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

    def read(self) -> list[Frame]:
        """Waits briefly, and returns an empty list if nothing came. Raises BusError when the
        connection is lost."""

    def close(self) -> None:
        """Leaves the bus. Does not raise, so it is safe after a lost connection."""
