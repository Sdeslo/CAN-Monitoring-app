"""The Log viewer tab: plots signals of MF4/MDF logs, decoding raw CAN with a DBC database."""

from collections.abc import Callable
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from cantools.database import Database
from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QGuiApplication, QPalette, QShowEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QSplitter,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from can_monitor.database.document import Document
from can_monitor.logs.mdf_log import ChannelRef, Decoded, Frames, LogFile, Trace, decode
from can_monitor.ui.bit_layout import signal_color

FROM_EDITOR = "Database editor"
OTHER_DBC = "Other DBC file…"
ONE_GRAPH = "One graph"
GRAPH_EACH = "One graph per signal"
GRAPH_HEIGHT_PX = 140
LEFT_AXIS_WIDTH_PX = 110
SHOWN_UNKNOWN_IDS = 5


class LogViewer(QWidget):
    def __init__(self, editor_document: Callable[[], Document]) -> None:
        super().__init__()
        self._editor_document = editor_document
        self._log: LogFile | None = None
        self._frames: Frames | None = None
        self._other_database: tuple[Path, Database] | None = None
        self._decoded_with: tuple | None = None
        self._entries: dict[str, Trace | ChannelRef] = {}
        self._channels: dict[str, ChannelRef] = {}
        self._read: dict[str, Trace] = {}

        toolbar = QToolBar()
        open_log = QAction("Open log…", self)
        open_log.triggered.connect(self._choose_log)
        toolbar.addAction(open_log)
        toolbar.addSeparator()
        toolbar.addWidget(QLabel(" Decode with "))
        self._database_choice = QComboBox()
        self._database_choice.addItems([FROM_EDITOR, OTHER_DBC])
        self._database_choice.activated.connect(self._database_chosen)
        toolbar.addWidget(self._database_choice)

        self._status = QLabel("Open an MF4 or MDF log.")
        self._status.setWordWrap(True)

        self._filter = QLineEdit(placeholderText="Find a signal")
        self._filter.textChanged.connect(self._apply_filter)
        self._list = QListWidget()
        self._list.itemChanged.connect(lambda _: self._plot())
        self._layout_choice = QComboBox()
        self._layout_choice.addItems([GRAPH_EACH, ONE_GRAPH])
        self._layout_choice.currentIndexChanged.connect(lambda _: self._plot())
        self._points = QCheckBox("Show points")
        self._points.toggled.connect(lambda _: self._plot())
        self._from = QLineEdit(placeholderText="From (s)")
        self._to = QLineEdit(placeholderText="To (s)")
        for box in (self._from, self._to):
            box.editingFinished.connect(self._apply_time_range)

        side = QWidget()
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.addWidget(self._filter)
        side_layout.addWidget(self._list, 1)
        side_layout.addWidget(self._layout_choice)
        side_layout.addWidget(self._points)
        time_row = QHBoxLayout()
        time_row.addWidget(self._from)
        time_row.addWidget(self._to)
        side_layout.addLayout(time_row)

        palette = self.palette()
        pg.setConfigOptions(
            background=palette.color(QPalette.Base), foreground=palette.color(QPalette.Text)
        )
        self._graphs = pg.GraphicsLayoutWidget()
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setWidget(self._graphs)
        self._plots: list[pg.PlotItem] = []

        splitter = QSplitter()
        splitter.addWidget(side)
        splitter.addWidget(self._scroll)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([300, 1000])

        layout = QVBoxLayout(self)
        layout.addWidget(toolbar)
        layout.addWidget(self._status)
        layout.addWidget(splitter, 1)
        self._plot()

    # Loading

    def _choose_log(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Open log", "", "MF4/MDF logs (*.mf4 *.mdf *.dat);;All files (*)"
        )
        if path:
            self.open_log(Path(path))

    def open_log(self, path: Path) -> None:
        with _busy():
            try:
                log = LogFile(path)
                frames = log.frames()
                channels = log.channels()
            except ValueError as error:
                self._status.setText(str(error))
                return
        if self._log:
            self._log.close()
        self._log, self._frames, self._read = log, frames, {}
        self._channels = {channel.label: channel for channel in channels}
        self._decoded_with = None
        self._decode()

    def _database_chosen(self) -> None:
        if self._database_choice.currentText() == OTHER_DBC:
            path, _ = QFileDialog.getOpenFileName(self, "Decode with", "", "DBC files (*.dbc)")
            if not path:
                self._database_choice.setCurrentText(self._database_label())
                return
            try:
                database = Document.open(Path(path)).database
            except ValueError as error:
                self._status.setText(str(error))
                self._database_choice.setCurrentText(self._database_label())
                return
            self._other_database = (Path(path), database)
            if self._database_choice.count() > 2:
                self._database_choice.removeItem(2)
            self._database_choice.addItem(Path(path).name)
            self._database_choice.setCurrentIndex(2)
        self._decode()

    def _database_label(self) -> str:
        return self._database_choice.itemText(2) if self._other_database else FROM_EDITOR

    def _database(self) -> tuple[tuple, Database, str]:
        """(what it was decoded with, so it's done again only after a change, database, name)"""
        if self._database_choice.currentText() == FROM_EDITOR or not self._other_database:
            document = self._editor_document()
            name = document.path.name if document.path else "the new database"
            return (id(document), document.revision), document.database, name
        path, database = self._other_database
        return (path,), database, path.name

    def showEvent(self, event: QShowEvent) -> None:
        # The editor's database may have changed while this tab was hidden.
        super().showEvent(event)
        if self._log and self._database()[0] != self._decoded_with:
            self._decode()

    def _decode(self) -> None:
        if self._log is None:
            return
        key, database, database_name = self._database()
        decoded = None
        if self._frames is not None:
            with _busy():
                decoded = decode(self._frames, database)
        self._decoded_with = key
        self._read = {}  # Their value names may come from the database.
        checked = self._checked_labels()
        self._entries = {trace.label: trace for trace in decoded.traces} if decoded else {}
        self._entries.update(self._channels)
        self._status.setText(self._describe(decoded, database, database_name))
        self._fill_list(checked)

    def _describe(self, decoded: Decoded | None, database: Database, database_name: str) -> str:
        name = self._log.path.name
        parts = []
        if decoded is not None:
            parts.append(
                f"{name}: {decoded.frame_count:,} CAN frames, {decoded.decoded_count:,} decoded "
                f"with {database_name}."
            )
            if decoded.unknown_ids:
                shown = ", ".join(
                    f"{i:08X}" if extended else f"{i:03X}"
                    for i, extended in decoded.unknown_ids[:SHOWN_UNKNOWN_IDS]
                )
                more = len(decoded.unknown_ids) - SHOWN_UNKNOWN_IDS
                parts.append(
                    f"{decoded.frame_count - decoded.decoded_count:,} frames have IDs "
                    f"the database doesn't have: {shown}{f' and {more} more' if more > 0 else ''}."
                )
            if decoded.short_count:
                parts.append(
                    f"{decoded.short_count:,} frames were too short for some of their signals, "
                    "which were left out."
                )
        if self._channels:
            count = len(self._channels)
            parts.append(f"{count:,} signal{'s' if count != 1 else ''} already decoded in the log")
            parts[-1] += (
                f", value names from {database_name}."
                if database.messages
                else ": open a DBC in the Database editor to name their values."
            )
        if not parts:
            parts.append(f"{name} has no CAN frames and no signals.")
        return " ".join(parts)

    # Signal list

    def _checked_labels(self) -> set[str]:
        return {
            self._list.item(row).text()
            for row in range(self._list.count())
            if self._list.item(row).checkState() == Qt.Checked
        }

    def _fill_list(self, checked: set[str]) -> None:
        self._list.blockSignals(True)
        self._list.clear()
        for label in sorted(self._entries, key=str.lower):
            item = QListWidgetItem(label)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if label in checked else Qt.Unchecked)
            self._list.addItem(item)
        self._list.blockSignals(False)
        self._apply_filter()
        self._plot()

    def _apply_filter(self) -> None:
        words = self._filter.text().lower().split()
        for row in range(self._list.count()):
            item = self._list.item(row)
            item.setHidden(not all(word in item.text().lower() for word in words))

    def _trace(self, label: str) -> Trace:
        entry = self._entries[label]
        if isinstance(entry, Trace):
            return entry
        if label not in self._read:
            trace = self._log.read(entry)
            if not trace.value_names:
                # Loggers often store the numbers only: take the table of the database
                # signal with that name, when only one has it.
                _, database, _ = self._database()
                same_name = [
                    signal
                    for message in database.messages
                    for signal in message.signals
                    if signal.name == trace.name
                ]
                if len(same_name) == 1 and same_name[0].choices:
                    choices = same_name[0].choices
                    trace.value_names = {int(k): str(v) for k, v in choices.items()}
            self._read[label] = trace
        return self._read[label]

    # Plots

    def _plot(self) -> None:
        self._graphs.clear()
        self._plots = []
        labels = [label for label in sorted(self._checked_labels(), key=str.lower)]
        if not labels:
            self._graphs.addLabel("Check signals in the list to plot them.")
            self._graphs.setMinimumHeight(0)
            return
        traces = [self._trace(label) for label in labels]
        symbol = {"symbol": "o", "symbolSize": 4} if self._points.isChecked() else {}
        if self._layout_choice.currentText() == ONE_GRAPH:
            plot = self._add_plot(0)
            plot.addLegend()
            for i, trace in enumerate(traces):
                self._add_curve(plot, trace, i, symbol, name=_with_unit(trace.label, trace.unit))
            units = {trace.unit for trace in traces}
            if len(units) == 1 and "" not in units:
                _label_unit(plot, units.pop())
            self._graphs.setMinimumHeight(0)
        else:
            for i, trace in enumerate(traces):
                plot = self._add_plot(i)
                plot.setTitle(_with_unit(trace.label, trace.unit), size="9pt")
                self._add_curve(plot, trace, i, symbol)
                if trace.unit:
                    _label_unit(plot, trace.unit)
                if trace.value_names:
                    plot.getAxis("left").setTicks(
                        [
                            [
                                (value, f"{name} ({value})")
                                for value, name in trace.value_names.items()
                            ]
                        ]
                    )
            self._graphs.setMinimumHeight(GRAPH_HEIGHT_PX * len(traces))
        self._plots[-1].setLabel("bottom", "Time", units="s")
        self._apply_time_range()

    def _add_plot(self, row: int) -> pg.PlotItem:
        plot = self._graphs.addPlot(row=row, col=0)
        plot.showGrid(x=True, y=True, alpha=0.2)
        plot.setDownsampling(auto=True, mode="peak")
        plot.setClipToView(True)
        # The same axis width in every graph, so the same time sits at the same place.
        plot.getAxis("left").setWidth(LEFT_AXIS_WIDTH_PX)
        if self._plots:
            plot.setXLink(self._plots[0])
        self._plots.append(plot)
        return plot

    def _add_curve(self, plot: pg.PlotItem, trace: Trace, index: int, symbol: dict, **options):
        color = signal_color(index)
        if symbol:
            options |= symbol | {"symbolBrush": color, "symbolPen": None}
        plot.plot(trace.timestamps, trace.values, pen=pg.mkPen(color, width=1.5), **options)

    def _apply_time_range(self) -> None:
        if not self._plots:
            return
        start, end = _seconds(self._from.text()), _seconds(self._to.text())
        if start is None and end is None:
            for plot in self._plots:
                plot.enableAutoRange()
            return
        times = [self._trace(label).timestamps for label in self._checked_labels()]
        times = [t for t in times if len(t)]
        low = start if start is not None else min((t[0] for t in times), default=0.0)
        high = end if end is not None else max((t[-1] for t in times), default=low + 1)
        self._plots[0].setXRange(low, max(high, low + 1e-6), padding=0)
        for plot in self._plots:
            plot.enableAutoRange(axis="y")
            plot.setAutoVisible(y=True)


def _label_unit(plot: pg.PlotItem, unit: str) -> None:
    # As text, not pyqtgraph's units=, which would rescale values to SI prefixes (krpm).
    plot.setLabel("left", unit)


def _with_unit(label: str, unit: str) -> str:
    return f"{label} [{unit}]" if unit else label


def _seconds(text: str) -> float | None:
    try:
        value = float(text.replace(",", "."))
    except ValueError:
        return None
    return value if np.isfinite(value) else None


class _busy:
    def __enter__(self) -> None:
        QGuiApplication.setOverrideCursor(Qt.WaitCursor)

    def __exit__(self, *_) -> None:
        QGuiApplication.restoreOverrideCursor()
