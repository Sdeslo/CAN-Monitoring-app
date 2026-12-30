"""Frames of a log, and playing them again with the time that passed between them."""

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from can_monitor.core.frame import Frame
from can_monitor.core.recording import BIT_RATE_SWITCH, EXTENDED, FD, REMOTE, SENT

# How late a frame may be and still catch up. Any later, and the frames after it would come as a
# burst: the whole replay moves back instead.
MAX_LATE_S = 0.05
MIN_LOOP_S = 0.01


@dataclass
class LoggedFrames:
    """In time order. Arrays rather than Frames, which take ten times the memory."""

    times_s: np.ndarray
    """From the first frame."""
    ids: np.ndarray
    lengths: np.ndarray
    flags: np.ndarray
    """Those of core/recording.py."""
    channels: np.ndarray
    """Indexes in channel_names."""
    channel_names: list[str]
    offsets: np.ndarray
    """Where each frame's bytes start in data."""
    data: bytes

    def __len__(self) -> int:
        return len(self.ids)

    @property
    def duration_s(self) -> float:
        return float(self.times_s[-1])

    @property
    def is_extended(self) -> np.ndarray:
        return (self.flags & EXTENDED) != 0

    @property
    def is_fd(self) -> np.ndarray:
        return (self.flags & FD) != 0

    def frame(self, row: int) -> Frame:
        flags, length = int(self.flags[row]), int(self.lengths[row])
        start = int(self.offsets[row])
        is_remote = bool(flags & REMOTE)
        return Frame(
            float(self.times_s[row]),
            int(self.ids[row]),
            b"" if is_remote else self.data[start : start + length],
            length,
            bool(flags & EXTENDED),
            is_remote,
            bool(flags & FD),
            bool(flags & BIT_RATE_SWITCH),
            bool(flags & SENT),
        )


class Replay:
    """The sender plays it, one lock around every change. The window only reads the properties.
    `now_s` is time.perf_counter() everywhere."""

    def __init__(
        self,
        log: LoggedFrames,
        rows: Sequence[int],
        start_s: float,
        end_s: float,
        speed: float = 1.0,
        is_looping: bool = False,
    ) -> None:
        """The rows to send must be in time order, between start_s and end_s, and not empty."""
        self._log, self._rows = log, rows
        self._start_s, self._end_s = start_s, end_s
        self._speed, self._is_looping = speed, is_looping
        self._loop_s = max((end_s - start_s) / speed, MIN_LOOP_S)
        self._index = 0
        self._origin_s: float | None = None
        """When the start of the log's chosen part is played."""
        self._paused_s: float | None = None
        self.behind_s = 0.0
        """How much the replay moved back because frames couldn't leave in time."""
        self.is_finished = False
        """Set by the sender, once the last frame has left."""

    @property
    def is_paused(self) -> bool:
        return self._paused_s is not None

    @property
    def is_all_taken(self) -> bool:
        return self._index == len(self._rows)

    @property
    def next_s(self) -> float | None:
        """When the next frame is due. None while there is none to send."""
        if self.is_all_taken or self._paused_s is not None or self._origin_s is None:
            return None
        return self._origin_s + self._offset_s(self._index)

    def position_s(self, now_s: float) -> float:
        """In the log."""
        if self.is_finished:
            return self._end_s
        if self._origin_s is None:
            return self._start_s
        now_s = now_s if self._paused_s is None else self._paused_s
        position_s = self._start_s + (now_s - self._origin_s) * self._speed
        return min(max(position_s, self._start_s), self._end_s)

    def start(self, now_s: float) -> None:
        self._origin_s = now_s

    def pause(self, now_s: float) -> None:
        if self._paused_s is None:
            self._paused_s = now_s

    def resume(self, now_s: float) -> None:
        if self._paused_s is not None:
            self._origin_s += now_s - self._paused_s
            self._paused_s = None

    def take(self, now_s: float) -> Frame:
        """The frame that is due."""
        late_s = now_s - self.next_s
        if late_s > MAX_LATE_S:
            self._origin_s += late_s
            self.behind_s += late_s
        frame = self._log.frame(self._rows[self._index])
        self._index += 1
        if self.is_all_taken and self._is_looping:
            self._index = 0
            self._origin_s += self._loop_s
        return frame

    def _offset_s(self, index: int) -> float:
        return (float(self._log.times_s[self._rows[index]]) - self._start_s) / self._speed
