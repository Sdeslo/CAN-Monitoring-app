"""Made-up traffic, to use the app without an adapter."""

import math
import time
from collections import deque

from can_monitor.core.frame import Frame

READ_PERIOD_S = 0.005
MAX_FRAMES_PER_READ = 2_000
# Bus time of an 8-byte frame at 1 Mbit/s without stuff bits: the most the bus can deliver.
FULL_LOAD_FRAMES_PER_S = 1_000_000 / (47 + 8 * 8)
FULL_LOAD_ID_COUNT = 40


class SimulatedBus:
    """A few periodic messages of every kind, or a full 1 Mbit/s bus."""

    malformed_count = 0
    can_send = True
    send_problem = ""
    unconfirmed_count = 0

    def __init__(self, is_full_load: bool = False) -> None:
        if is_full_load:
            period_s = FULL_LOAD_ID_COUNT / FULL_LOAD_FRAMES_PER_S
            self._messages = [
                (period_s, Frame(0, 0x100 + i, b"", 8)) for i in range(FULL_LOAD_ID_COUNT)
            ]
        else:
            self._messages = [
                (0.010, Frame(0, 0x0C0, b"", 8)),
                (0.020, Frame(0, 0x1A0, b"", 6)),
                (0.100, Frame(0, 0x3E8, b"", 2)),
                (0.050, Frame(0, 0x18FF_50E5, b"", 8, is_extended=True)),
                (0.100, Frame(0, 0x400, b"", 32, is_fd=True, has_bit_rate_switch=True)),
                (1.000, Frame(0, 0x7DF, b"", 8, is_remote=True)),
            ]
        self._sent: deque[Frame] = deque()
        self._start_s = time.time()
        # Spread over their period, like messages of independent devices.
        self._next_times_s = [
            self._start_s + period_s * i / len(self._messages)
            for i, (period_s, _) in enumerate(self._messages)
        ]

    def read(self) -> list[Frame]:
        time.sleep(READ_PERIOD_S)
        now_s = time.time()
        frames = [self._sent.popleft() for _ in range(len(self._sent))]
        for i, (period_s, template) in enumerate(self._messages):
            while self._next_times_s[i] <= now_s and len(frames) < MAX_FRAMES_PER_READ:
                time_s = self._next_times_s[i]
                data = b"" if template.is_remote else self._data(time_s, template.length, i)
                frames.append(template._replace(time_s=time_s, data=data))
                self._next_times_s[i] += period_s
        frames.sort(key=lambda frame: frame.time_s)
        return frames

    def send(self, frame: Frame) -> None:
        self._sent.append(frame._replace(time_s=time.time(), is_sent=True))

    def close(self) -> None:
        pass

    def _data(self, time_s: float, length: int, seed: int) -> bytes:
        wave = int(127 + 127 * math.sin((time_s - self._start_s) * (1 + seed % 5)))
        return bytes((wave + 16 * k) & 0xFF for k in range(length))
