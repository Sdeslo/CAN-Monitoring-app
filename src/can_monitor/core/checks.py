"""Passes or fails a device on what one of its signals does after a fault."""

import operator
from collections.abc import Iterable
from enum import Enum

COMPARISONS = {
    "=": operator.eq,
    "≠": operator.ne,
    "<": operator.lt,
    "≤": operator.le,
    ">": operator.gt,
    "≥": operator.ge,
}
# Frames reach the app after a delay: wait for them before saying that nothing came.
GRACE_S = 0.2


class Goal(Enum):
    REACH = "must reach"
    STAY = "must stay"


class Verdict(Enum):
    NOT_RUN = "Not run"
    RUNNING = "Running"
    PASSED = "Passed"
    FAILED = "Failed"
    NOT_VALID = "Not valid"
    """The test itself went wrong, so it says nothing about the device."""


class Check:
    """All times are Unix times. The window is `window_s` long, from the first frame the fault
    hits."""

    def __init__(self, goal: Goal, comparison: str, window_s: float) -> None:
        self._goal = goal
        self._compare = COMPARISONS[comparison]
        self._window_s = window_s
        self._target = 0.0
        self._latest: float | None = None
        self._before: float | None = None
        """The last value before the fault."""
        self.verdict = Verdict.NOT_RUN
        self.reason = ""
        self.after_s: float | None = None
        """From the first frame hit to the value that decided."""
        self.value: float | None = None
        """The latest one the verdict is based on."""

    def start(self, target: float) -> None:
        self._target = target
        self.verdict, self.reason = Verdict.RUNNING, ""
        self.after_s = self.value = None
        self._before = self._latest

    def update(
        self, values: Iterable[tuple[float, float]], hit_s: float | None, now_s: float
    ) -> None:
        """Takes the values received since the last call, as (time, value). hit_s must be read after
        them, so that none is taken for a value from before the fault."""
        for time_s, value in values:
            self._latest = value
            if self.verdict is not Verdict.RUNNING:
                continue
            if hit_s is None or time_s <= hit_s:
                self._before = value
            elif time_s <= hit_s + self._window_s:
                self._judge(time_s - hit_s, value)
        if self.verdict is Verdict.RUNNING and hit_s is not None:
            self._check_before()
            is_over = now_s > hit_s + self._window_s + GRACE_S
            if is_over and self.verdict is Verdict.RUNNING:
                self._finish()

    def abandon(self, reason: str) -> None:
        if self.verdict is Verdict.RUNNING:
            self._decide(Verdict.NOT_VALID, reason)

    def forget(self) -> None:
        """Values of a former connection say nothing about this one."""
        self._latest = None

    def _is_met(self, value: float) -> bool:
        return self._compare(value, self._target)

    def _check_before(self) -> None:
        if self._before is None:
            return
        if self._goal is Goal.REACH and self._is_met(self._before):
            self._decide(Verdict.NOT_VALID, "it was already so before the fault")
        elif self._goal is Goal.STAY and not self._is_met(self._before):
            self._decide(Verdict.NOT_VALID, "it was not so before the fault")

    def _judge(self, after_s: float, value: float) -> None:
        self._check_before()
        if self.verdict is not Verdict.RUNNING:
            return
        self.value = value
        if self._is_met(value) == (self._goal is Goal.REACH):
            self.after_s = after_s
            self._decide(Verdict.PASSED if self._goal is Goal.REACH else Verdict.FAILED)

    def _finish(self) -> None:
        if self.value is None:
            self._decide(Verdict.FAILED, "the message was not received")
        else:
            self._decide(Verdict.PASSED if self._goal is Goal.STAY else Verdict.FAILED)

    def _decide(self, verdict: Verdict, reason: str = "") -> None:
        self.verdict, self.reason = verdict, reason
