"""Sends frames, once or repeatedly, on its own thread: the window is too slow to keep time."""

import logging
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Hashable
from dataclasses import dataclass

from can_monitor.buses.bus import SendError
from can_monitor.core.frame import Frame

logger = logging.getLogger(__name__)
# Waiting for an event is only precise to about 16 ms on Windows; sleeping is, to about 1 ms.
COARSE_WAIT_S = 0.020
SLEEP_S = 0.005
PROBLEM_S = 2.0
LOAD_KEY = "load"
# Kept waiting for the bus by the load: enough to fill it, without piling up in the driver.
LOAD_MAX_WAITING = 64
LOAD_RETRY_S = 0.001
# How late the load may be and still catch up. Any later, and it would come as a burst.
LOAD_MAX_LATE_S = 0.05


@dataclass
class _Repeat:
    frame: Frame
    period_s: float
    next_s: float


@dataclass
class _Load:
    make_frame: Callable[[], Frame]
    spacing_s: Callable[[Frame], float]
    next_s: float


class Sender:
    def __init__(
        self, send: Callable[[Frame], None], waiting_count: Callable[[], int] = lambda: 0
    ) -> None:
        self._send = send
        self._waiting_count = waiting_count
        self._load: _Load | None = None
        self._changed = threading.Condition()
        self._once: deque[tuple[Hashable, Frame]] = deque()
        self._repeats: dict[Hashable, _Repeat] = {}
        self._is_closed = False
        self._problem = ""
        self._problem_s = 0.0
        self.counts: Counter[Hashable] = Counter()
        """Frames the adapter accepted, by key."""
        self._thread = threading.Thread(target=self._run, name="can-send", daemon=True)
        self._thread.start()

    @property
    def problem(self) -> str:
        """Why a frame was refused in the last seconds, or empty."""
        return self._problem if time.monotonic() - self._problem_s < PROBLEM_S else ""

    def send_once(self, key: Hashable, frame: Frame) -> None:
        with self._changed:
            self._once.append((key, frame))
            self._changed.notify()

    def repeat(self, key: Hashable, frame: Frame, period_s: float) -> None:
        """Starts now, or changes a frame already repeating without disturbing its rhythm."""
        with self._changed:
            known = self._repeats.get(key)
            if known and known.period_s == period_s:
                known.frame = frame
            else:
                self._repeats[key] = _Repeat(frame, period_s, time.perf_counter())
            self._changed.notify()

    def start_load(
        self, make_frame: Callable[[], Frame], spacing_s: Callable[[Frame], float]
    ) -> None:
        """Sends a new frame each time, and waits `spacing_s` of it before the next one. Counted
        under LOAD_KEY."""
        with self._changed:
            self._load = _Load(make_frame, spacing_s, time.perf_counter())
            self._changed.notify()

    def stop_load(self) -> None:
        with self._changed:
            self._load = None

    def stop(self, key: Hashable) -> None:
        with self._changed:
            self._repeats.pop(key, None)

    def stop_all(self) -> None:
        with self._changed:
            self._load = None
            self._repeats.clear()
            self._once.clear()

    def close(self) -> None:
        """Returns once nothing more will be sent."""
        with self._changed:
            self._is_closed = True
            self._changed.notify()
        self._thread.join()

    def _run(self) -> None:
        while (due := self._wait_for_frame()) is not None:
            key, frame = due
            try:
                self._send(frame)
                self.counts[key] += 1
            except SendError as error:
                self._note(str(error))
            except Exception:
                logger.exception("Sending CAN frame %X stopped on an unexpected error.", frame[1])
                self.stop_all()
                self._note("Unexpected error while sending. The details are in the console.")

    def _note(self, problem: str) -> None:
        self._problem, self._problem_s = problem, time.monotonic()

    def _wait_for_frame(self) -> tuple[Hashable, Frame] | None:
        """The next frame, once it is due. None when closed."""
        while True:
            with self._changed:
                if self._is_closed:
                    return None
                if self._once:
                    return self._once.popleft()
                now_s = time.perf_counter()
                key, repeat = min(
                    self._repeats.items(), key=lambda item: item[1].next_s, default=(None, None)
                )
                wait_s = min(
                    (timed.next_s for timed in (repeat, self._load) if timed), default=None
                )
                if wait_s is None:
                    self._changed.wait()
                    continue
                wait_s -= now_s
                # Repeated messages go first: the load must not disturb their rhythm.
                if repeat and repeat.next_s <= now_s:
                    repeat.next_s += repeat.period_s
                    if repeat.next_s < now_s:
                        # Too late for the next one too: skip frames rather than send a burst.
                        repeat.next_s = now_s + repeat.period_s
                    return key, repeat.frame
                if wait_s <= 0:
                    load = self._load
                    load.next_s = max(load.next_s, now_s - LOAD_MAX_LATE_S)
                    if self._waiting_count() < LOAD_MAX_WAITING:
                        frame = load.make_frame()
                        load.next_s += load.spacing_s(frame)
                        return LOAD_KEY, frame
                    wait_s = LOAD_RETRY_S
                if wait_s > COARSE_WAIT_S:
                    self._changed.wait(wait_s - COARSE_WAIT_S)
                    continue
            time.sleep(min(wait_s, SLEEP_S))
