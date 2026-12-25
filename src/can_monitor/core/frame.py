from typing import NamedTuple


class Frame(NamedTuple):
    time_s: float
    """When the PC received it (Unix time). The adapter does not timestamp frames, so USB delays
    of a few milliseconds are included."""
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
