import html
import math
from collections.abc import Iterable

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QEvent, QTimer
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QLabel, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

from can_monitor.core.frame import Frame
from can_monitor.core.history import HISTORY_S, History
from can_monitor.database.live import LiveDecoder, SignalKey, frame_key
from can_monitor.ui.bit_layout import signal_color
from can_monitor.ui.graphs import (
    GRAPH_EACH,
    GRAPH_HEIGHT_PX,
    LEFT_AXIS_WIDTH_PX,
    ONE_GRAPH,
    add_plot,
    find_states,
    fit_values,
    graph_height,
    label_unit,
    name_states,
    state_positions,
    with_unit,
)

SPANS_S = {"10 s": 10, "30 s": 30, "1 min": 60, "5 min": HISTORY_S}
DEFAULT_SPAN = "30 s"
LAYOUTS = (GRAPH_EACH, ONE_GRAPH)


class _Graph:
    def __init__(self, key: SignalKey, decoder: LiveDecoder, color_index: int) -> None:
        self.key = key
        self.color_index = color_index
        self.definition = decoder.definition(key)
        self.unit, self.value_names = decoder.unit_and_names(key)
        self.title = with_unit(f"{key.name} ({decoder.definition(key)[0]})", self.unit)
        self.history = History()
        self.plot: pg.PlotItem | None = None
        self.curve: pg.PlotDataItem | None = None
        self.axis_width = LEFT_AXIS_WIDTH_PX
        self.height = 0
        self.states: list[float] = []
        self.forget()

    def forget(self) -> None:
        self.history = History()
        self.states = []
        # Every value so far, or None once the signal turns out to be a number.
        self._seen: set[float] | None = set() if self.value_names else None

    def add(self, time_s: float, value: float) -> bool:
        """Says whether the states changed, and so the axis."""
        self.history.add(time_s, value if math.isfinite(value) else math.nan)
        if self._seen is None or value in self._seen:
            return False
        self._seen.add(value)
        if not math.isfinite(value) or len(self._seen) > 2 * len(self.value_names):
            self._seen = None
        states = find_states(self._seen or (), self.value_names)
        has_changed, self.states = states != self.states, states
        return has_changed


class LiveGraphs(QWidget):
    """Follows the traffic while live. Otherwise it stays still, to be zoomed and moved."""

    def __init__(self) -> None:
        super().__init__()
        self.start_s = 0.0
        self.colors: dict[SignalKey, QColor] = {}
        """Of the signals that have a graph."""
        self._decoder: LiveDecoder | None = None
        self._graphs: list[_Graph] = []
        self._by_frame: dict[tuple[int, bool], list[_Graph]] = {}
        self._span_s = SPANS_S[DEFAULT_SPAN]
        self._layout = GRAPH_EACH
        self._is_live = False
        # The time at the right edge: the last frame of any ID, so that a signal that stops
        # leaves a gap and a bus that stops doesn't scroll away.
        self._latest_s = self._shown_s = 0.0
        self._has_news = False

        self._canvas = pg.GraphicsLayoutWidget()
        # Fills the room there is, down to its minimum height. Else its preferred one adds a scroll.
        self._canvas.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        # Above the shared graph rather than on it, where it would hide the curves.
        self._legend = QLabel(wordWrap=True)
        self._legend.setContentsMargins(10, 8, 10, 0)
        content = QWidget(autoFillBackground=True)
        content.setBackgroundRole(QPalette.Base)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        content_layout.addWidget(self._legend)
        content_layout.addWidget(self._canvas, 1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(content)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(scroll)
        self._rebuild()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        # Later, because Qt is still going through the graphs here: replacing them now crashes.
        if event.type() == QEvent.PaletteChange and hasattr(self, "_canvas"):
            QTimer.singleShot(0, self, self._rebuild)

    def set_decoder(self, decoder: LiveDecoder, recent: Iterable[Frame]) -> None:
        """Signals that the database no longer has lose their graph; those whose definition
        changed start again from the recent frames."""
        had_messages = self._decoder is not None and not self._decoder.is_empty
        self._decoder = decoder
        graphs, recent = [], list(recent)
        for graph in self._graphs:
            definition = decoder.definition(graph.key)
            if definition != graph.definition:
                if definition is None:
                    continue
                graph = self._make_graph(graph.key, graph.color_index, recent)
            graphs.append(graph)
        if graphs != self._graphs or had_messages == decoder.is_empty:
            self._set_graphs(graphs)

    def toggle(self, key: SignalKey, recent: Iterable[Frame]) -> None:
        graphs = [graph for graph in self._graphs if graph.key != key]
        if len(graphs) == len(self._graphs):
            used = {graph.color_index for graph in graphs}
            color_index = next(i for i in range(len(used) + 1) if i not in used)
            graphs.append(self._make_graph(key, color_index, recent))
        self._set_graphs(graphs)

    def remove_all(self) -> None:
        self._set_graphs([])

    def record(self, frames: list[Frame]) -> None:
        """Also while not live, so that there is no hole afterwards."""
        if not frames:
            return
        self._latest_s = frames[-1].time_s
        self._has_news = True
        have_states_changed = False
        for frame in frames:
            for graph in self._by_frame.get(frame_key(frame), ()):
                have_states_changed |= self._add(graph, frame)
        if have_states_changed:
            self._fit_axes()

    def clear(self) -> None:
        for graph in self._graphs:
            graph.forget()
        self._latest_s = self._shown_s = self.start_s
        self._fit_axes()
        self._draw()

    def set_span(self, text: str) -> None:
        self._span_s = SPANS_S[text]
        self._draw()
        self._show_span()

    def set_layout(self, text: str) -> None:
        self._layout = text
        self._rebuild()

    @property
    def can_rescale(self) -> bool:
        """While live, the graphs already fit and can't be zoomed."""
        return bool(self._graphs) and not self._is_live

    def rescale(self) -> None:
        for graph in self._graphs:
            fit_values(graph.plot)
        self._show_span()

    def refresh(self, is_live: bool) -> None:
        if is_live != self._is_live:
            self._is_live = is_live
            self._apply_live()
            self._draw()
        elif is_live and self._has_news and self.isVisible():
            self._draw()

    @property
    def _is_shared(self) -> bool:
        """Signals drawn together show plain numbers: one axis can't hold the names of several.
        A signal alone looks the same in both layouts."""
        return self._layout == ONE_GRAPH and len(self._graphs) > 1

    def _make_graph(self, key: SignalKey, color_index: int, recent: Iterable[Frame]) -> _Graph:
        graph = _Graph(key, self._decoder, color_index)
        for frame in recent:
            if frame_key(frame) == (key.can_id, key.is_extended):
                self._add(graph, frame)
        return graph

    def _add(self, graph: _Graph, frame: Frame) -> bool:
        value = self._decoder.physical_value(frame, graph.key.name)
        return value is not None and graph.add(frame.time_s, value)

    def _set_graphs(self, graphs: list[_Graph]) -> None:
        self._graphs = graphs
        self._by_frame = {}
        self.colors.clear()
        for graph in graphs:
            frame = (graph.key.can_id, graph.key.is_extended)
            self._by_frame.setdefault(frame, []).append(graph)
            self.colors[graph.key] = signal_color(graph.color_index)
        self._rebuild()

    def _rebuild(self) -> None:
        old_plot = next((graph.plot for graph in self._graphs if graph.plot), None)
        zoom = old_plot.viewRange()[0] if old_plot and not self._is_live else None
        self._canvas.clear()
        self._show_legend()
        pg.setConfigOptions(foreground=self.palette().color(QPalette.Text))
        self._canvas.setBackground(self.palette().color(QPalette.Base))
        if not self._graphs:
            has_database = self._decoder is not None and not self._decoder.is_empty
            self._canvas.addLabel(
                "Open a line above (click its ID), then click a signal to graph it."
                if has_database
                else "Pick a DBC file in “Decode with” to graph its signals."
            )
            self._canvas.setMinimumHeight(0)
            return
        first = None
        for row, graph in enumerate(self._graphs):
            if self._is_shared:
                graph.plot = first or add_plot(self._canvas, 0, None)
            else:
                graph.plot = add_plot(self._canvas, row, first)
                graph.plot.setTitle(graph.title, size="9pt")
                if graph.unit:
                    label_unit(graph.plot, graph.unit)
            first = first or graph.plot
            # Any wider, and Qt draws a busy signal many times slower.
            pen = pg.mkPen(self.colors[graph.key], width=1)
            graph.curve = graph.plot.plot(pen=pen, connect="finite")
        units = {graph.unit for graph in self._graphs}
        if self._is_shared and len(units) == 1 and "" not in units:
            label_unit(first, units.pop())
        self._graphs[-1].plot.setLabel("bottom", "Time (s)")
        self._apply_live()
        self._fit_axes()
        self._draw()
        if zoom:
            first.setXRange(*zoom, padding=0)
        else:
            self._show_span()

    def _show_legend(self) -> None:
        self._legend.setVisible(self._is_shared)
        self._legend.setText(
            " &nbsp; ".join(
                f'<span style="white-space: nowrap"><span style="color: '
                f'{self.colors[graph.key].name()}">■</span>&nbsp;{html.escape(graph.title)}</span>'
                for graph in self._graphs
            )
            if self._is_shared
            else ""
        )

    def _apply_live(self) -> None:
        for graph in self._graphs:
            graph.plot.setMouseEnabled(x=not self._is_live, y=not self._is_live)
            if self._is_live:
                fit_values(graph.plot)

    def _fit_axes(self) -> None:
        if not self._graphs:
            return
        if self._is_shared:
            self._canvas.setMinimumHeight(GRAPH_HEIGHT_PX)
            return
        metrics = self.fontMetrics()
        for graph in self._graphs:
            graph.axis_width = LEFT_AXIS_WIDTH_PX
            if graph.states:
                graph.axis_width = name_states(graph.plot, graph.states, graph.value_names, metrics)
            else:
                graph.plot.getAxis("left").setTicks(None)
            graph.height = graph_height(graph.states)
            graph.plot.setMinimumHeight(graph.height)
        # The same in every graph, so the same time sits at the same place.
        width = max(graph.axis_width for graph in self._graphs)
        for graph in self._graphs:
            graph.plot.getAxis("left").setWidth(width)
        self._canvas.setMinimumHeight(sum(graph.height for graph in self._graphs))

    def _draw(self) -> None:
        self._has_news = False
        if self._is_live:
            self._shown_s = self._latest_s
        # Everything while still, to look back further than the span.
        since_s = self._shown_s - self._span_s if self._is_live else -math.inf
        for graph in self._graphs:
            times_s, values = graph.history.since(since_s)
            if graph.states and not self._is_shared:
                values = state_positions(values, graph.states)
            graph.curve.setData(times_s - self.start_s, np.asarray(values, dtype=float))
        if self._is_live:
            self._show_span()

    def _show_span(self) -> None:
        if self._graphs:
            low = max(0.0, self._shown_s - self.start_s - self._span_s)
            self._graphs[0].plot.setXRange(low, low + self._span_s, padding=0)
