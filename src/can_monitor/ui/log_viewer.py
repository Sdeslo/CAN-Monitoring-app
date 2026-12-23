"""The Log viewer tab: plots signals of MF4/MDF logs, decoding raw CAN with a DBC database."""

from collections.abc import Callable
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from cantools.database import Database
from PySide6.QtCore import QEvent, Qt, QTimer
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
from can_monitor.database.fields import physical_value_names
from can_monitor.logs.mdf_log import (
    ChannelRef,
    Decoded,
    Frames,
    LogFile,
    Trace,
    decode,
)
from can_monitor.ui.bit_layout import signal_color
from can_monitor.ui.database_choice import DatabaseChoice
from can_monitor.ui.graphs import (
    LEFT_AXIS_WIDTH_PX,
    add_plot,
    find_states,
    fit_values,
    graph_height,
    label_unit,
    name_states,
    state_positions,
    with_unit,
)
from can_monitor.ui.theme import TOOLBAR_ICON_SIZE, set_icon, set_kind

ONE_GRAPH = "One graph"
GRAPH_EACH = "One graph per signal"
SHOWN_UNKNOWN_IDS = 5


class LogViewer(QWidget):
    def __init__(self, editor_document: Callable[[], Document]) -> None:
        super().__init__()
        self._log: LogFile | None = None
        self._frames: Frames | None = None
        self._decoded_with: tuple[Document, int] | None = None
        self._entries: dict[str, Trace | ChannelRef] = {}
        self._channels: dict[str, ChannelRef] = {}
        self._read: dict[str, Trace] = {}

        toolbar = QToolBar()
        toolbar.setIconSize(TOOLBAR_ICON_SIZE)
        open_log = QAction("Open log…", self)
        open_log.triggered.connect(self._choose_log)
        toolbar.addAction(open_log)
        set_icon(open_log, "open")
        toolbar.widgetForAction(open_log).setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        toolbar.addSeparator()
        toolbar.addWidget(QLabel(" Decode with "))
        self.database_choice = DatabaseChoice(editor_document)
        self.database_choice.changed.connect(self._decode)
        self.database_choice.failed.connect(lambda error: self._status.setText(error))
        toolbar.addWidget(self.database_choice)
        toolbar.addSeparator()
        self.rescale = QAction("Rescale", self)
        self.rescale.setToolTip("Fit the graphs to their signals again, after a zoom or a move")
        self.rescale.triggered.connect(self._apply_time_range)
        toolbar.addAction(self.rescale)
        set_icon(self.rescale, "rescale")
        toolbar.widgetForAction(self.rescale).setToolButtonStyle(Qt.ToolButtonTextBesideIcon)

        self._status = QLabel("Open an MF4 or MDF log.")
        self._status.setWordWrap(True)
        set_kind(self._status, "muted")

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
        layout.setContentsMargins(16, 10, 16, 16)
        layout.addWidget(toolbar)
        layout.addWidget(self._status)
        layout.addWidget(splitter, 1)
        self._plot()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        # The graphs don't follow the palette by themselves. Later, because Qt is still going
        # through the graphs here: replacing them now crashes.
        if event.type() == QEvent.PaletteChange and hasattr(self, "_plots"):
            QTimer.singleShot(0, self, self._plot)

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

    def showEvent(self, event: QShowEvent) -> None:
        # The editor's database may have changed while this tab was hidden.
        super().showEvent(event)
        document = self.database_choice.document
        if self._log and (document, document.revision) != self._decoded_with:
            self._decode()

    def _decode(self) -> None:
        if self._log is None:
            return
        document = self.database_choice.document
        database = document.database
        database_name = document.path.name if document.path else "the new database"
        decoded = None
        if self._frames is not None:
            with _busy():
                decoded = decode(self._frames, database)
        self._decoded_with = (document, document.revision)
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
                same_name = [
                    signal
                    for message in self.database_choice.document.database.messages
                    for signal in message.signals
                    if signal.name == trace.name
                ]
                if len(same_name) == 1 and same_name[0].choices:
                    trace.value_names = physical_value_names(same_name[0])
            self._read[label] = trace
        return self._read[label]

    # Plots

    def _plot(self) -> None:
        self._graphs.clear()
        self._plots = []
        pg.setConfigOptions(foreground=self.palette().color(QPalette.Text))
        self._graphs.setBackground(self.palette().color(QPalette.Base))
        labels = [label for label in sorted(self._checked_labels(), key=str.lower)]
        self.rescale.setEnabled(bool(labels))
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
                self._add_curve(plot, trace, i, symbol, name=with_unit(trace.label, trace.unit))
            units = {trace.unit for trace in traces}
            if len(units) == 1 and "" not in units:
                label_unit(plot, units.pop())
            self._graphs.setMinimumHeight(0)
        else:
            metrics = self.fontMetrics()
            axis_width, total_height = LEFT_AXIS_WIDTH_PX, 0
            for i, trace in enumerate(traces):
                plot = self._add_plot(i)
                plot.setTitle(with_unit(trace.label, trace.unit), size="9pt")
                states = _states(trace)
                positions = state_positions(trace.values, states) if states else None
                self._add_curve(plot, trace, i, symbol, positions)
                height = graph_height(states)
                plot.setMinimumHeight(height)
                total_height += height
                if trace.unit:
                    label_unit(plot, trace.unit)
                if states:
                    needed = name_states(plot, states, trace.value_names, metrics)
                    axis_width = max(axis_width, needed)
            # The same in every graph, so the same time sits at the same place.
            for plot in self._plots:
                plot.getAxis("left").setWidth(axis_width)
            self._graphs.setMinimumHeight(total_height)
        self._plots[-1].setLabel("bottom", "Time", units="s")
        self._apply_time_range()

    def _add_plot(self, row: int) -> pg.PlotItem:
        plot = add_plot(self._graphs, row, self._plots[0] if self._plots else None)
        self._plots.append(plot)
        return plot

    def _add_curve(
        self, plot: pg.PlotItem, trace: Trace, index: int, symbol: dict, values=None, **options
    ):
        color = signal_color(index)
        if symbol:
            options |= symbol | {"symbolBrush": color, "symbolPen": None}
        values = trace.values if values is None else values
        plot.plot(trace.timestamps, values, pen=pg.mkPen(color, width=1.5), **options)

    def _apply_time_range(self) -> None:
        """Shows the chosen times, or else all of every signal: fitting each graph by itself
        would only follow the first one, since they share their time axis."""
        if not self._plots:
            return
        start, end = _seconds(self._from.text()), _seconds(self._to.text())
        times = [self._trace(label).timestamps for label in self._checked_labels()]
        times = [t for t in times if len(t)]
        low = start if start is not None else min((t[0] for t in times), default=0.0)
        high = end if end is not None else max((t[-1] for t in times), default=low + 1)
        # Room at the edges for the first and last points, unless the user chose the times.
        padding = None if start is None and end is None else 0
        self._plots[0].setXRange(low, max(high, low + 1e-6), padding=padding)
        for plot in self._plots:
            fit_values(plot)


def _states(trace: Trace) -> list[float]:
    if not trace.value_names or not np.isfinite(trace.values).all():
        return []
    return find_states(np.unique(trace.values).tolist(), trace.value_names)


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
