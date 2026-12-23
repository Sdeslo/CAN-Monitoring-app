"""What the rest of the app needs from a CAN adapter."""

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from can_monitor.core.frame import Frame


class BusError(Exception):
    """The message is shown to the user."""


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
    @property
    def malformed_count(self) -> int:
        """Error frames, and data from the adapter that was not a valid frame."""

    def read(self) -> list[Frame]:
        """Waits briefly, and returns an empty list if nothing came. Raises BusError when the
        connection is lost."""

    def close(self) -> None:
        """Leaves the bus. Does not raise, so it is safe after a lost connection."""
