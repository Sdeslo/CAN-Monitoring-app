"""Random frames, to load a bus."""

import random
from dataclasses import dataclass, field

from can_monitor.core.frame import Frame


@dataclass
class RandomTraffic:
    low_id: int
    high_id: int
    lengths: tuple[int, ...]
    is_extended: bool = False
    is_fd: bool = False
    _random: random.Random = field(default_factory=random.Random)

    def next_frame(self) -> Frame:
        length = self._random.choice(self.lengths)
        return Frame(
            time_s=0.0,
            can_id=self._random.randint(self.low_id, self.high_id),
            data=self._random.randbytes(length),
            length=length,
            is_extended=self.is_extended,
            is_fd=self.is_fd,
            has_bit_rate_switch=self.is_fd,
        )
