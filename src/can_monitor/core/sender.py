"""Sends frames, once or repeatedly, on its own thread: the window is too slow to keep time."""

import logging
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Hashable
from dataclasses import dataclass

from can_monitor.buses.bus import SendError
from can_monitor.core.faults import Fault
from can_monitor.core.frame import Frame
from can_monitor.core.replay import Replay

logger = logging.getLogger(__name__)
# Waiting for an event is only precise to about 16 ms on Windows; sleeping is, to about 1 ms.
COARSE_WAIT_S = 0.020
SLEEP_S = 0.005
PROBLEM_S = 2.0
LOAD_KEY = "load"
REPLAY_KEY = "replay"
# Kept waiting for the bus by the load or a replay: enough to fill it, without piling up in the
# driver.
MAX_WAITING = 64
RETRY_S = 0.001
# How late the load may be and still catch up. Any later, and it would come as a burst.
LOAD_MAX_LATE_S = 0.05


type FrameSource = Frame | Callable[[], Frame]
"""A frame, or what makes a new one each time."""


@dataclass
class _Repeat:
    source: FrameSource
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
        self._replay: Replay | None = None
        self._faults: tuple[Fault, ...] = ()
        self._changed = threading.Condition()
        self._once: deque[tuple[Hashable, FrameSource]] = deque()
        self._repeats: dict[Hashable, _Repeat] = {}
        self._is_closed = False
        self._problem = ""
        self._problem_s = 0.0
        self.counts: Counter[Hashable] = Counter()
        """Frames the adapter accepted, by key."""
        self.refused_counts: Counter[Hashable] = Counter()
        self.dropped_counts: Counter[Hashable] = Counter()
        """Frames a fault dropped on purpose."""
        self._thread = threading.Thread(target=self._run, name="can-send", daemon=True)
        self._thread.start()

    @property
    def problem(self) -> str:
        """Why a frame was refused in the last seconds, or empty."""
        return self._problem if time.monotonic() - self._problem_s < PROBLEM_S else ""

    def send_once(self, key: Hashable, source: FrameSource) -> None:
        with self._changed:
            self._once.append((key, source))
            self._changed.notify()

    def repeat(self, key: Hashable, source: FrameSource, period_s: float) -> None:
        """Starts now, or changes a frame already repeating without disturbing its rhythm."""
        with self._changed:
            known = self._repeats.get(key)
            if known and known.period_s == period_s:
                known.source = source
            else:
                self._repeats[key] = _Repeat(source, period_s, time.perf_counter())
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

    @property
    def replay(self) -> Replay | None:
        """Playing or paused."""
        return self._replay

    def start_replay(self, replay: Replay) -> None:
        """Instead of one already playing. Counted under REPLAY_KEY, from zero."""
        with self._changed:
            replay.start(time.perf_counter())
            self._replay = replay
            for counts in (self.counts, self.refused_counts, self.dropped_counts):
                counts[REPLAY_KEY] = 0
            self._changed.notify()

    def pause_replay(self) -> None:
        with self._changed:
            if self._replay:
                self._replay.pause(time.perf_counter())

    def resume_replay(self) -> None:
        with self._changed:
            if self._replay:
                self._replay.resume(time.perf_counter())
                self._changed.notify()

    def stop_replay(self) -> None:
        """It can't go on afterwards, but still tells where it stopped."""
        with self._changed:
            self._end_replay()

    def _end_replay(self) -> None:
        if self._replay:
            self._replay.pause(time.perf_counter())
            self._replay = None

    def start_fault(self, fault: Fault) -> None:
        """In everything sent from now on, except the load."""
        with self._changed:
            fault.start(time.perf_counter())
            self._faults += (fault,)

    def stop_fault(self, fault: Fault) -> None:
        with self._changed:
            self._faults = tuple(other for other in self._faults if other is not fault)

    def stop(self, key: Hashable) -> None:
        with self._changed:
            self._repeats.pop(key, None)

    def stop_all(self) -> None:
        with self._changed:
            self._load = None
            self._end_replay()
            self._faults = ()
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
            key, source = due
            try:
                frame = source() if callable(source) else source
                if key != LOAD_KEY:
                    frame = self._with_faults(frame)
                if frame is None:
                    self.dropped_counts[key] += 1
                else:
                    self._send(frame)
                    self.counts[key] += 1
            except SendError as error:
                self.refused_counts[key] += 1
                self._note(str(error))
            except Exception:
                logger.exception("Sending stopped on an unexpected error, at message %s.", key)
                self.stop_all()
                self._note("Unexpected error while sending. The details are in the console.")

            if key == REPLAY_KEY:
                self._finish_replay()

    def _with_faults(self, frame: Frame) -> Frame | None:
        now_s = time.perf_counter()
        for fault in self._faults:
            if frame is not None:
                frame = fault.apply(frame, now_s)
        return frame

    def _finish_replay(self) -> None:
        with self._changed:
            if self._replay and self._replay.is_all_taken:
                self._replay.is_finished = True
                self._replay = None

    def _note(self, problem: str) -> None:
        self._problem, self._problem_s = problem, time.monotonic()

    def _wait_for_frame(self) -> tuple[Hashable, FrameSource] | None:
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
                replay = self._replay if self._replay and self._replay.next_s else None
                wait_s = min(
                    (timed.next_s for timed in (repeat, replay, self._load) if timed), default=None
                )
                if wait_s is None:
                    self._changed.wait()
                    continue
                wait_s -= now_s
                # Repeated messages go first, so that nothing disturbs their rhythm.
                if repeat and repeat.next_s <= now_s:
                    repeat.next_s += repeat.period_s
                    if repeat.next_s < now_s:
                        # Too late for the next one too: skip frames rather than send a burst.
                        repeat.next_s = now_s + repeat.period_s
                    return key, repeat.source
                if wait_s <= 0:
                    is_full = self._waiting_count() >= MAX_WAITING
                    if replay and replay.next_s <= now_s and not is_full:
                        return REPLAY_KEY, replay.take(now_s)
                    if load := self._load:
                        load.next_s = max(load.next_s, now_s - LOAD_MAX_LATE_S)
                        if load.next_s <= now_s and not is_full:
                            frame = load.make_frame()
                            load.next_s += load.spacing_s(frame)
                            return LOAD_KEY, frame
                    wait_s = RETRY_S
                if wait_s > COARSE_WAIT_S:
                    self._changed.wait(wait_s - COARSE_WAIT_S)
                    continue
            time.sleep(min(wait_s, SLEEP_S))
