# /// script
# requires-python = ">=3.11"
# dependencies = ["PySide6", "pyqtgraph", "numpy", "cantools"]
# ///
"""Throwaway prototype: does a Python GUI stay smooth on a full CAN bus?

A simulated adapter sends SLCAN text at full bus speed. A reader thread parses and decodes every
frame while the window shows a live table, a scrolling trace and 10 plots.

    uv run prototype/ui_load_test.py              classic CAN, 1 Mbit/s
    uv run prototype/ui_load_test.py --fd         CAN FD, 64-byte frames at 1/5 Mbit/s
    uv run prototype/ui_load_test.py --seconds 15 measure, print the results and quit
"""

import argparse
import math
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np
import pyqtgraph as pg
from cantools.database import Database
from cantools.database.can import Message, Signal
from cantools.database.conversion import BaseConversion
from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QHeaderView, QLabel, QMainWindow, QSplitter, QTableView, QVBoxLayout, QWidget,
)

MESSAGE_COUNT = 40
PLOT_COUNT = 10
TRACE_ROWS = 1_000
GUI_PERIOD_MS = 40
PROBE_PERIOD_MS = 5
LOOP_SECONDS = 2
# Bus time of one frame without stuff bits, which is the fastest the bus can deliver.
CLASSIC_FRAMES_PER_S = int(1e6 / (47 + 8 * 8))
FD_FRAMES_PER_S = int(1 / (30 / 1e6 + (64 * 8 + 35) / 5e6))


@dataclass(frozen=True)
class Frame:
    time_s: float
    can_id: int
    data: bytes
    values: dict


class Simulator:
    """Stands in for the serial port: read() returns the text a full bus produced since last time."""

    def __init__(self, is_fd: bool):
        self.rate = FD_FRAMES_PER_S if is_fd else CLASSIC_FRAMES_PER_S
        signals_per_message = 32 if is_fd else 4
        self.database = Database([
            Message(0x100 + m, f"Message{m:02}", signals_per_message * 2, [
                Signal(f"M{m:02}_S{s:02}", s * 16, 16, conversion=BaseConversion.factory(0.1, 0),
                       unit="rpm")
                for s in range(signals_per_message)
            ], is_fd=is_fd)
            for m in range(MESSAGE_COUNT)
        ])
        header = "b{:03X}F" if is_fd else "t{:03X}8"
        self._line_bytes = len(header.format(0)) + signals_per_message * 4 + 1
        # Whole number of message cycles, so the loop repeats without a jump.
        self._loop_frames = self.rate * LOOP_SECONDS // MESSAGE_COUNT * MESSAGE_COUNT
        lines = []
        for i in range(self._loop_frames):
            m = i % MESSAGE_COUNT
            phase = 2 * math.pi * i / self._loop_frames
            data = b"".join(
                int(30_000 + 20_000 * math.sin(phase * (1 + m % 5) + s)).to_bytes(2, "little")
                for s in range(signals_per_message))
            lines.append(header.format(0x100 + m) + data.hex().upper() + "\r")
        self._loop = "".join(lines).encode()
        self._sent = 0
        self._start_s = time.perf_counter()

    def frames_due(self) -> int:
        return int((time.perf_counter() - self._start_s) * self.rate)

    def read(self) -> bytes:
        first = self._sent % self._loop_frames
        count = min(self.frames_due() - self._sent, self._loop_frames - first, 2_000)
        self._sent += count
        return self._loop[first * self._line_bytes:(first + count) * self._line_bytes]


class History:
    """Recent samples of one signal. Each is written twice so the latest N are one NumPy slice."""

    def __init__(self, capacity: int):
        self._capacity = capacity
        self._times = np.zeros(2 * capacity)
        self._values = np.zeros(2 * capacity)
        self._count = 0

    def extend(self, times: np.ndarray, values: np.ndarray) -> None:
        index = (self._count + np.arange(len(times))) % self._capacity
        for offset in (0, self._capacity):
            self._times[index + offset] = times
            self._values[index + offset] = values
        self._count += len(times)

    def latest(self) -> tuple[np.ndarray, np.ndarray]:
        size = min(self._count, self._capacity)
        end = self._count % self._capacity + self._capacity
        return self._times[end - size:end].copy(), self._values[end - size:end].copy()


class Reader(threading.Thread):
    def __init__(self, source: Simulator, plotted: list[tuple[int, str]], window_s: float):
        super().__init__(daemon=True)
        self.lock = threading.Lock()
        self.latest: dict[int, Frame] = {}
        self.counts: dict[int, int] = {}
        self.trace: deque[Frame] = deque(maxlen=TRACE_ROWS)
        self.frame_count = 0
        self.max_lag_frames = 0
        self.error: Exception | None = None
        self.is_running = True
        self._source = source
        self._plotted = plotted
        message_rate = source.rate / MESSAGE_COUNT
        capacity = int(window_s * message_rate)
        self.histories = [History(capacity) for _ in plotted]
        # Start with a full window: that is the slowest case to draw.
        now = time.perf_counter()
        for k, history in enumerate(self.histories):
            times = np.linspace(now - window_s, now, capacity, endpoint=False)
            history.extend(times, 3_000 + 2_000 * np.sin(times * (k + 1)))

    def run(self) -> None:
        try:
            while self.is_running:
                self._read_once()
                time.sleep(0.002)
        except Exception as error:
            self.error = error
            raise

    def _read_once(self) -> None:
        frames = self._parse(self._source.read())
        if not frames:
            return
        samples: dict[int, list[Frame]] = {}
        for frame in frames:
            samples.setdefault(frame.can_id, []).append(frame)
        with self.lock:
            self.trace.extend(frames)
            self.frame_count += len(frames)
            self.max_lag_frames = max(
                self.max_lag_frames, self._source.frames_due() - self.frame_count)
            for can_id, group in samples.items():
                self.latest[can_id] = group[-1]
                self.counts[can_id] = self.counts.get(can_id, 0) + len(group)
            for history, (can_id, name) in zip(self.histories, self._plotted):
                group = samples.get(can_id)
                if group:
                    history.extend(np.array([f.time_s for f in group]),
                                   np.array([f.values[name] for f in group]))

    def _parse(self, text: bytes) -> list[Frame]:
        now = time.perf_counter()
        decode = self._source.database.decode_message
        frames = []
        for line in text.split(b"\r"):
            if line:
                can_id = int(line[1:4], 16)
                data = bytes.fromhex(line[5:].decode())
                frames.append(Frame(now, can_id, data, decode(can_id, data)))
        return frames


class Table(QAbstractTableModel):
    def __init__(self, headers: list[str], row_count: int):
        super().__init__()
        self._headers = headers
        self._row_count = row_count
        self._rows: list[tuple[Frame, int]] = []

    def update(self, rows: list[tuple[Frame, int]]) -> None:
        self._rows = rows
        self.dataChanged.emit(
            self.index(0, 0), self.index(self._row_count - 1, len(self._headers) - 1))

    def rowCount(self, parent=QModelIndex()) -> int:
        return self._row_count

    def columnCount(self, parent=QModelIndex()) -> int:
        return len(self._headers)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return self._headers[section]

    def data(self, index, role=Qt.DisplayRole):
        if role != Qt.DisplayRole or index.row() >= len(self._rows):
            return None
        frame, count = self._rows[index.row()]
        column = self._headers[index.column()]
        if column == "Time":
            return f"{frame.time_s:.3f}"
        if column == "Count":
            return str(count)
        if column == "ID":
            return f"{frame.can_id:03X}"
        if column == "Data":
            return frame.data.hex(" ").upper()
        return "  ".join(f"{name}={value:.1f}" for name, value in frame.values.items())


@dataclass
class Measurements:
    """GUI timings in ms. `stall` is how late a 5 ms timer fires: the delay a click would feel."""

    gaps: list[float] = field(default_factory=list)
    stalls: list[float] = field(default_factory=list)


class Window(QMainWindow):
    def __init__(self, reader: Reader, plotted: list[tuple[int, str]], window_s: float, title: str):
        super().__init__()
        self.setWindowTitle(title)
        self.resize(1500, 900)
        self.measurements = Measurements()
        self._reader = reader
        self._window_s = window_s
        self._last_refresh_s = self._last_probe_s = self._rate_start_s = time.perf_counter()
        self._rate_start_count = 0

        self._by_id = Table(["ID", "Count", "Data", "Signals"], MESSAGE_COUNT)
        self._trace = Table(["Time", "ID", "Data", "Signals"], TRACE_ROWS)
        tables = QSplitter(Qt.Vertical)
        for model in (self._by_id, self._trace):
            view = QTableView()
            view.setModel(model)
            view.verticalHeader().hide()
            view.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
            view.horizontalHeader().setStretchLastSection(True)
            view.setColumnWidth(2, 190)
            tables.addWidget(view)

        plots = pg.GraphicsLayoutWidget()
        self._curves = []
        self._plots = []
        for k, (_, name) in enumerate(plotted):
            plot = plots.addPlot(row=k // 2, col=k % 2, title=name)
            plot.setYRange(0, 6_000)
            plot.setClipToView(True)
            plot.setDownsampling(auto=True, mode="peak")
            self._plots.append(plot)
            self._curves.append(plot.plot(pen=pg.intColor(k, PLOT_COUNT)))

        splitter = QSplitter()
        splitter.addWidget(tables)
        splitter.addWidget(plots)
        splitter.setSizes([700, 800])
        self._status = QLabel()
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.addWidget(self._status)
        layout.addWidget(splitter, 1)
        self.setCentralWidget(body)

        self._refresh_timer = self._start_timer(GUI_PERIOD_MS, self._refresh)
        self._probe_timer = self._start_timer(PROBE_PERIOD_MS, self._probe)

    def _start_timer(self, period_ms: int, callback) -> QTimer:
        timer = QTimer(self)
        timer.setTimerType(Qt.PreciseTimer)
        timer.timeout.connect(callback)
        timer.start(period_ms)
        return timer

    def _probe(self) -> None:
        now = time.perf_counter()
        self.measurements.stalls.append(
            max(0.0, (now - self._last_probe_s) * 1e3 - PROBE_PERIOD_MS))
        self._last_probe_s = now

    def _refresh(self) -> None:
        if self._reader.error:
            self._status.setText(f"The reader stopped: {self._reader.error!r}")
            return
        now = time.perf_counter()
        self.measurements.gaps.append((now - self._last_refresh_s) * 1e3)
        self._last_refresh_s = now
        with self._reader.lock:
            by_id = [(f, self._reader.counts[i]) for i, f in sorted(self._reader.latest.items())]
            trace = [(f, 0) for f in reversed(self._reader.trace)]
            series = [history.latest() for history in self._reader.histories]
            frame_count = self._reader.frame_count
        self._by_id.update(by_id)
        self._trace.update(trace)
        for plot, curve, (times, values) in zip(self._plots, self._curves, series):
            curve.setData(times - now, values)
            plot.setXRange(-self._window_s, 0, padding=0)
        if now - self._rate_start_s >= 1:
            rate = (frame_count - self._rate_start_count) / (now - self._rate_start_s)
            recent = self.measurements.gaps[-25:]
            self._status.setText(
                f"{rate:,.0f} frames/s   |   {1e3 * len(recent) / sum(recent):.0f} refreshes/s   |   "
                f"worst freeze in the last second: {max(self.measurements.stalls[-200:]):.0f} ms")
            self._rate_start_s, self._rate_start_count = now, frame_count


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fd", action="store_true", help="CAN FD instead of classic CAN")
    parser.add_argument("--window", type=float, default=10, help="seconds shown in the plots")
    parser.add_argument("--seconds", type=float, help="measure for this long, then quit")
    parser.add_argument("--screenshot", help="save the window to this PNG before quitting")
    args = parser.parse_args()

    app = QApplication(sys.argv[:1])
    source = Simulator(args.fd)
    plotted = [(0x100 + k, f"M{k:02}_S00") for k in range(PLOT_COUNT)]
    reader = Reader(source, plotted, args.window)
    window = Window(reader, plotted, args.window, "CAN prototype: simulated full bus")
    if args.seconds:
        window.setAttribute(Qt.WA_ShowWithoutActivating)
    window.show()
    reader.start()

    marks = {}

    def begin() -> None:
        # Opening the window is slow once and would hide the steady behaviour.
        window.measurements = Measurements()
        marks.update(wall=time.perf_counter(), cpu=time.process_time(), frames=reader.frame_count)
        reader.max_lag_frames = 0

    def end() -> None:
        wall_s = time.perf_counter() - marks["wall"]
        cpu_s = time.process_time() - marks["cpu"]
        gaps, stalls = (np.array(x) for x in
                        (window.measurements.gaps, window.measurements.stalls))
        print(f"frames/s        offered {source.rate:,}, handled "
              f"{(reader.frame_count - marks['frames']) / wall_s:,.0f}")
        print(f"reader lag      worst {reader.max_lag_frames / source.rate * 1e3:.0f} ms")
        print(f"refreshes/s     {len(gaps) / wall_s:.1f} (target {1000 / GUI_PERIOD_MS:.0f})")
        print(f"refresh gap ms  median {np.median(gaps):.0f}, 95% {np.percentile(gaps, 95):.0f}, "
              f"worst {gaps.max():.0f}")
        print(f"freeze ms       median {np.median(stalls):.0f}, 95% "
              f"{np.percentile(stalls, 95):.0f}, worst {stalls.max():.0f}")
        print(f"CPU             {100 * cpu_s / wall_s:.0f}% of one core")
        if args.screenshot:
            window.grab().save(args.screenshot)
        app.quit()

    if args.seconds:
        QTimer.singleShot(3_000, begin)
        QTimer.singleShot(3_000 + int(args.seconds * 1_000), end)
    app.exec()
    reader.is_running = False
    reader.join(timeout=2)
    return 1 if reader.error else 0


if __name__ == "__main__":
    sys.exit(main())
