"""Every frame of a connection, kept on disk so that long recordings don't fill the memory."""

import shutil
import struct
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator

from can_monitor.core.frame import Frame

RECORD = struct.Struct("<dIBB")  # time, ID, length, flags; then the data
EXTENDED, REMOTE, FD, BIT_RATE_SWITCH, SENT = (1 << i for i in range(5))
READ_BYTES = 1 << 20
MIN_FREE_BYTES = 1 << 30
SPACE_CHECK_PERIOD_S = 1.0


class Recording:
    """The bus thread adds frames; the window stops it, then reads it back. The file has no name
    and disappears with the app, so it must be saved in a real format."""

    def __init__(self) -> None:
        """Raises OSError when the disk doesn't allow it."""
        self._file = tempfile.TemporaryFile(prefix="can-monitor-")  # noqa: SIM115
        self._lock = threading.Lock()
        self._start_s = time.monotonic()
        self._stop_s: float | None = None
        self._next_space_check_s = 0.0
        self.frame_count = 0
        self.problem = ""
        """Why it stopped by itself. Shown to the user."""

    @property
    def is_running(self) -> bool:
        return self._stop_s is None

    @property
    def duration_s(self) -> float:
        end_s = time.monotonic() if self._stop_s is None else self._stop_s
        return end_s - self._start_s

    def add(self, frames: Iterable[Frame]) -> None:
        """Never raises: a full disk must not end the connection."""
        with self._lock:
            if self._stop_s is not None:
                return
            try:
                self._check_space()
                records = [_pack(frame) for frame in frames]
                self._file.write(b"".join(records))
                self.frame_count += len(records)
            except OSError as error:
                self._stop_s = time.monotonic()
                self.problem = f"Recording stopped: {error.strerror or error}."

    def stop(self) -> None:
        with self._lock:
            if self._stop_s is None:
                self._stop_s = time.monotonic()

    def chunks(self, frame_count: int) -> Iterator[list[Frame]]:
        """All frames, oldest first, in lists of this many. Only once stopped."""
        self._file.seek(0)
        data, position, chunk = b"", 0, []
        for _ in range(self.frame_count):
            # The longest record: a CAN FD frame.
            if len(data) - position < RECORD.size + 64:
                data, position = data[position:] + self._file.read(READ_BYTES), 0
            time_s, can_id, length, flags = RECORD.unpack_from(data, position)
            position += RECORD.size
            data_end = position if flags & REMOTE else position + length
            chunk.append(
                Frame(
                    time_s,
                    can_id,
                    data[position:data_end],
                    length,
                    bool(flags & EXTENDED),
                    bool(flags & REMOTE),
                    bool(flags & FD),
                    bool(flags & BIT_RATE_SWITCH),
                    bool(flags & SENT),
                )
            )
            position = data_end
            if len(chunk) == frame_count:
                yield chunk
                chunk = []
        if chunk:
            yield chunk

    def close(self) -> None:
        """Deletes it."""
        self.stop()
        self._file.close()

    def _check_space(self) -> None:
        now_s = time.monotonic()
        if now_s >= self._next_space_check_s:
            self._next_space_check_s = now_s + SPACE_CHECK_PERIOD_S
            if shutil.disk_usage(tempfile.gettempdir()).free < MIN_FREE_BYTES:
                raise OSError("the disk is almost full")


def _pack(frame: Frame) -> bytes:
    flags = (
        frame.is_extended * EXTENDED
        | frame.is_remote * REMOTE
        | frame.is_fd * FD
        | frame.has_bit_rate_switch * BIT_RATE_SWITCH
        | frame.is_sent * SENT
    )
    return RECORD.pack(frame.time_s, frame.can_id, frame.length, flags) + frame.data
