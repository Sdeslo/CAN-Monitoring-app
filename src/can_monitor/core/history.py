from array import array
from bisect import bisect_left

import numpy as np

HISTORY_S = 300
# Trimmed in steps, because removing the oldest values moves all the others.
TRIM_STEP_S = 30
MAX_VALUES = 500_000


class History:
    """The last minutes of one signal."""

    def __init__(self) -> None:
        self._times_s = array("d")
        self._values = array("d")

    def __len__(self) -> int:
        return len(self._times_s)

    def add(self, time_s: float, value: float) -> None:
        self._times_s.append(time_s)
        self._values.append(value)
        if time_s - self._times_s[0] > HISTORY_S + TRIM_STEP_S:
            self._drop(bisect_left(self._times_s, time_s - HISTORY_S))
        elif len(self) > MAX_VALUES:
            self._drop(MAX_VALUES // 10)

    def since(self, time_s: float) -> tuple[np.ndarray, np.ndarray]:
        """Copies of the times and values, from the last one before time_s so that a line reaches
        the edge of its graph."""
        first = max(0, bisect_left(self._times_s, time_s) - 1)
        return np.array(self._times_s[first:]), np.array(self._values[first:])

    def _drop(self, count: int) -> None:
        del self._times_s[:count]
        del self._values[:count]
