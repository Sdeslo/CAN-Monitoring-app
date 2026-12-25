"""How long a frame occupies the bus, to turn traffic into a bus load."""

from functools import cache

from can_monitor.core.frame import Frame

# After five equal bits, the sender adds one opposite bit ("stuffing"). On the 15 bits of the
# checksum, which isn't computed here, that is half a bit on average.
CHECKSUM_STUFF_BITS = 0.5
CLASSIC_CHECKSUM_BITS = 15
# Delimiter, acknowledgement, end of frame and the gap before the next frame.
TAIL_BITS = 13
# CAN FD: stuff count and checksum, with their own fixed stuff bits, for up to 16 bytes and above.
FD_SHORT_CHECKSUM_BITS = 27
FD_LONG_CHECKSUM_BITS = 32
FD_LENGTH_CODES = {12: 9, 16: 10, 20: 11, 24: 12, 32: 13, 48: 14, 64: 15}


def frame_time_s(frame: Frame, bitrate: int, data_bitrate: int) -> float:
    dlc = FD_LENGTH_CODES.get(frame.length, frame.length)
    if frame.is_extended:
        # Start, 11 bits, two recessive bits, 18 bits.
        head = (frame.can_id >> 18) << 20 | 0b11 << 18 | frame.can_id & 0x3FFFF
        head_bits = 32
    else:
        head, head_bits = frame.can_id, 12
    if not frame.is_fd:
        # Remote; then reserved or type bits, which are all 0; then the length.
        head = (head << 1 | frame.is_remote) << 6 | dlc
        head_bits += 7
        stuff, state = _stuff_bits(head, head_bits, (0, 0))
        data_stuff, _ = _data_stuff_bits(frame.data, state)
        bits = head_bits + 8 * len(frame.data) + CLASSIC_CHECKSUM_BITS + TAIL_BITS
        return (bits + stuff + data_stuff + CHECKSUM_STUFF_BITS) / bitrate
    if frame.is_extended:
        head, head_bits = head << 3 | 0b010, head_bits + 3  # Reserved, FD, reserved.
    else:
        head, head_bits = head << 4 | 0b0010, head_bits + 4
    head, head_bits = head << 1 | frame.has_bit_rate_switch, head_bits + 1
    stuff, state = _stuff_bits(head, head_bits, (0, 0))
    code_stuff, state = _stuff_bits(dlc, 5, state)
    data_stuff, _ = _data_stuff_bits(frame.data, state)
    checksum = FD_SHORT_CHECKSUM_BITS if frame.length <= 16 else FD_LONG_CHECKSUM_BITS
    slow_bits = head_bits + stuff + TAIL_BITS
    fast_bits = 5 + code_stuff + 8 * len(frame.data) + data_stuff + checksum
    return slow_bits / bitrate + fast_bits / (
        data_bitrate if frame.has_bit_rate_switch else bitrate
    )


def _data_stuff_bits(data: bytes, state: tuple[int, int]) -> tuple[int, tuple[int, int]]:
    total = 0
    for byte in data:
        count, state = _stuff_byte(byte, state)
        total += count
    return total, state


def _stuff_bits(value: int, bits: int, state: tuple[int, int]) -> tuple[int, tuple[int, int]]:
    """How many bits are added to `value`. The state is the last bit and how often it repeated."""
    last, run = state
    count = 0
    for position in range(bits - 1, -1, -1):
        bit = value >> position & 1
        run = run + 1 if bit == last else 1
        last = bit
        if run == 5:
            count += 1
            last, run = 1 - bit, 1
    return count, (last, run)


@cache  # At most 256 bytes in 10 states.
def _stuff_byte(byte: int, state: tuple[int, int]) -> tuple[int, tuple[int, int]]:
    return _stuff_bits(byte, 8, state)
