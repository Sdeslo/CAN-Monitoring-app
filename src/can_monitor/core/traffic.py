import threading
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice

from can_monitor.core.frame import Frame

TRACE_MAX_FRAMES = 10_000
PERIOD_SMOOTHING = 0.1


@dataclass(frozen=True)
class IdSummary:
    latest: Frame
    count: int
    period_s: float | None
    """Smoothed, because USB delivers frames in groups."""


class Traffic:
    """Received frames, written by the bus thread and read by the window."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._trace: deque[Frame] = deque(maxlen=TRACE_MAX_FRAMES)
        self._by_id: dict[tuple[bool, int], IdSummary] = {}
        self._total = 0

    @property
    def total(self) -> int:
        """Frames since the start. Not reset by clear()."""
        return self._total

    def add(self, frames: Iterable[Frame]) -> None:
        with self._lock:
            for frame in frames:
                self._trace.append(frame)
                self._total += 1
                key = (frame.is_extended, frame.can_id)
                previous = self._by_id.get(key)
                self._by_id[key] = IdSummary(
                    frame, previous.count + 1 if previous else 1, _next_period(previous, frame)
                )

    def clear(self) -> None:
        with self._lock:
            self._trace.clear()
            self._by_id.clear()

    def summaries(self) -> list[IdSummary]:
        """One per ID, standard IDs first."""
        with self._lock:
            return [summary for _, summary in sorted(self._by_id.items(), key=lambda kv: kv[0])]

    def frames_since(self, total: int) -> tuple[list[Frame], int]:
        """Frames added after `total` was read, oldest first and as far back as kept, and the new
        total to pass next time."""
        with self._lock:
            count = min(self._total - total, len(self._trace))
            frames = list(islice(reversed(self._trace), count))
            frames.reverse()
            return frames, self._total


def _next_period(previous: IdSummary | None, frame: Frame) -> float | None:
    if previous is None:
        return None
    interval_s = frame.time_s - previous.latest.time_s
    if previous.period_s is None:
        return interval_s
    return previous.period_s + PERIOD_SMOOTHING * (interval_s - previous.period_s)
