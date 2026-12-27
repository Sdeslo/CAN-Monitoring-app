from typing import NamedTuple


class Frame(NamedTuple):
    time_s: float
    """Unix time. From the adapter's clock when it timestamps frames, else when the PC received it,
    a few milliseconds of USB delay included."""
    can_id: int
    data: bytes
    length: int
    """Data bytes. A remote frame announces a length but carries no data."""
    is_extended: bool = False
    is_remote: bool = False
    is_fd: bool = False
    has_bit_rate_switch: bool = False
    is_sent: bool = False
    """By this app, rather than received."""
