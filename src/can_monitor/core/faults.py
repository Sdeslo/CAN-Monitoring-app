"""Faults made on purpose in the frames this app sends, to test how a device reacts."""

import time

from can_monitor.core.frame import Frame


class Fault:
    """On one message. The sender applies it; the window only reads the properties. `now_s` is
    time.perf_counter() everywhere."""

    def __init__(
        self,
        can_id: int,
        is_extended: bool,
        flipped_bits: bytes | None = None,
        every: int = 1,
        duration_s: float | None = None,
    ) -> None:
        """Without flipped_bits, the frames are dropped. With it, its bits are inverted in the
        frame's data: whatever the way a checksum is calculated, its inverse is wrong. Hits one
        frame in `every`, from the first one, for duration_s or until stopped."""
        self._key = can_id, is_extended
        self._flipped_bits = flipped_bits.rstrip(b"\0") if flipped_bits is not None else None
        self._every = every
        self._duration_s = duration_s
        self._end_s: float | None = None
        self._seen_count = 0
        self.hit_count = 0
        self.first_hit_s: float | None = None
        """In Unix time, to compare with the times of received frames."""

    def start(self, now_s: float) -> None:
        self._seen_count = self.hit_count = 0
        self.first_hit_s = None
        self._end_s = None if self._duration_s is None else now_s + self._duration_s

    def is_over(self, now_s: float) -> bool:
        return self._end_s is not None and now_s >= self._end_s

    def apply(self, frame: Frame, now_s: float) -> Frame | None:
        """The frame to send, or None to drop it."""
        if (frame.can_id, frame.is_extended) != self._key or self.is_over(now_s):
            return frame
        bits = self._flipped_bits
        if bits is not None and len(frame.data) < len(bits):
            return frame  # Too short to hold the checksum.
        self._seen_count += 1
        if (self._seen_count - 1) % self._every:
            return frame
        self.hit_count += 1
        if self.first_hit_s is None:
            self.first_hit_s = time.time()
        if bits is None:
            return None
        flipped = bytes(a ^ b for a, b in zip(frame.data, bits, strict=False))
        return frame._replace(data=flipped + frame.data[len(bits) :])
