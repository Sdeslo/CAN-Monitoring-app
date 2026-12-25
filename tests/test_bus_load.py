import random

import pytest

from can_monitor.core.bus_load import frame_time_s
from can_monitor.core.frame import Frame
from can_monitor.core.random_traffic import RandomTraffic


def exact_classic_bits(frame: Frame) -> int:
    """Written out from the CAN standard, checksum included."""
    if frame.is_extended:
        bits = f"0{frame.can_id >> 18:011b}11{frame.can_id & 0x3FFFF:018b}"
    else:
        bits = f"0{frame.can_id:011b}"
    bits += f"{frame.is_remote:b}00{frame.length:04b}" + "".join(f"{b:08b}" for b in frame.data)
    checksum = 0
    for bit in bits:
        checksum = (checksum << 1) ^ (0x4599 if int(bit) ^ (checksum >> 14) else 0)
        checksum &= 0x7FFF
    bits += f"{checksum:015b}"
    sent = ""
    for bit in bits:
        sent += bit
        if len(sent) >= 5 and sent[-5:] == bit * 5:
            sent += "1" if bit == "0" else "0"
    return len(sent) + 13


def test_classic_frames_take_the_time_the_standard_says():
    rng = random.Random(1)
    errors = []
    for _ in range(500):
        is_extended = rng.random() < 0.5
        length = rng.randint(0, 8)
        data = bytes(length) if rng.random() < 0.3 else rng.randbytes(length)
        can_id = rng.getrandbits(29 if is_extended else 11)
        frame = Frame(0, can_id, data, length, is_extended)
        # The checksum's own stuff bits, at most four, are only estimated.
        errors.append(frame_time_s(frame, 1, 1) - exact_classic_bits(frame))
    assert max(map(abs, errors)) <= 4
    assert abs(sum(errors) / len(errors)) < 0.3


def test_fd_data_takes_less_time_at_a_faster_data_rate():
    frame = Frame(0, 0x123, b"\x55" * 64, 64, is_fd=True, has_bit_rate_switch=True)
    slow, fast = (frame_time_s(frame, 500_000, rate) for rate in (500_000, 2_000_000))
    # 30 bits at the slow rate, and 549 bits of length, data and checksum.
    assert slow == pytest.approx(579 / 500_000, rel=0.02)
    assert fast == pytest.approx(30 / 500_000 + 549 / 2_000_000, rel=0.02)


def test_random_traffic_stays_within_its_ids_and_lengths():
    traffic = RandomTraffic(0x500, 0x50F, (12, 16), is_fd=True)
    frames = [traffic.next_frame() for _ in range(500)]
    assert {frame.can_id for frame in frames} == set(range(0x500, 0x510))
    assert {frame.length for frame in frames} == {12, 16}
    assert all(len(frame.data) == frame.length and frame.is_fd for frame in frames)
