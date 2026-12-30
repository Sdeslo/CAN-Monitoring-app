import time
from collections import deque
from functools import partial

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QCloseEvent, QKeySequence
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from can_monitor.buses.bus import BusHealth, BusSettings, BusState, Mode
from can_monitor.buses.simulated import SimulatedBus
from can_monitor.buses.slcan import (
    BITRATE_COMMANDS,
    DATA_BITRATE_COMMANDS,
    NothingHeard,
    list_adapter_ports,
    open_slcan_bus,
)
from can_monitor.buses.vendor import VendorAdapter, list_vendor_adapters, open_vendor_bus
from can_monitor.core.bus_load import frame_time_s
from can_monitor.core.frame import Frame
from can_monitor.core.id_filter import IdFilter, parse_id_filter
from can_monitor.core.session import Session, SessionState
from can_monitor.core.traffic import TRACE_MAX_FRAMES, IdSummary, Traffic
from can_monitor.database.live import LiveDecoder, SignalKey
from can_monitor.ui.autodetect import NOTHING_HEARD, Autodetect
from can_monitor.ui.database_choice import DatabaseChoice
from can_monitor.ui.database_editor import DatabaseEditor
from can_monitor.ui.device_settings import DeviceSettings
from can_monitor.ui.live_graphs import DEFAULT_SPAN, LAYOUTS, SPANS_S, LiveGraphs
from can_monitor.ui.log_viewer import LogViewer
from can_monitor.ui.recorder import Recorder
from can_monitor.ui.send_tab import SendTab
from can_monitor.ui.tables import DATABASE_HEADERS, IdTable, TraceTable, make_expandable, make_view
from can_monitor.ui.theme import set_icon, set_kind

REFRESH_PERIOD_MS = 40
# Graphs cost more to draw than tables, and still move smoothly at half the rate.
REFRESHES_PER_GRAPH_DRAW = 2
SIDEBAR_WIDTH_PX = 168
DEFAULT_BITRATE = 500_000
SIMULATED = "simulated"
SIMULATED_FULL = "simulated-full"
SIMULATED_SETTINGS = BusSettings(1_000_000, 2_000_000, Mode.NORMAL)
LOAD_HINT = "Share of the time the bus is busy, calculated from the frames seen."
NO_BUS_LOAD = "Bus load: not connected"
MODE_HINTS = {
    Mode.LISTEN_ONLY: "Receives without ever driving the bus, so a wrong bitrate can't disturb it.",
    Mode.NORMAL: "Takes part in the bus: acknowledges the frames it receives.",
    Mode.LOOPBACK: "The adapter only hears itself. Nothing reaches the bus.",
}


ERRORS_HINT = (
    "Error frames, damaged data, and received frames the adapter had no room for.\n"
    "A count that keeps rising often means a wrong bitrate."
)
NO_BUS_STATE = "Only our own adapter tells, while connected and with recent firmware."
BUS_STATE_NAMES = {
    BusState.OK: "OK",
    BusState.WARNING: "Warning",
    BusState.PASSIVE: "Passive",
    BusState.BUS_OFF: "Bus off",
}
BUS_STATE_HINTS = {
    BusState.OK: "Few errors or none.",
    BusState.WARNING: "Many errors: an error count reached 96.",
    BusState.PASSIVE: "Too many errors: an error count reached 128. The adapter still works, "
    "but no longer interrupts damaged frames.",
    BusState.BUS_OFF: "The adapter left the bus after too many errors while sending. It keeps "
    "trying to rejoin.",
}
STATE_KINDS = {
    SessionState.CONNECTED: "success",
    SessionState.FAILED: "error",
}


def format_bitrate(bitrate: int) -> str:
    return f"{bitrate / 1e6:g} Mbit/s" if bitrate >= 1_000_000 else f"{bitrate / 1e3:g} kbit/s"


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("CAN Monitor")
        self.resize(1280, 820)
        self._traffic = Traffic()
        self._session: Session | None = None
        self._shown_state: tuple[SessionState, str] | None = None
        self._shown_health: BusHealth | None = None
        self._filter = IdFilter()
        self._seen_total = 0
        # What the tables show before filtering, so that the filter also works while paused.
        self._frames: deque[Frame] = deque(maxlen=TRACE_MAX_FRAMES)
        self._summaries: list[IdSummary] = []
        self._rate_start = (time.monotonic(), 0)
        self._busy_s = 0.0

        # Received while paused, for the tables. The graphs already have them.
        self._waiting: deque[Frame] = deque(maxlen=TRACE_MAX_FRAMES)

        self._graphs = LiveGraphs()
        self._ids = IdTable(self._graphs.colors)
        self._ids.signal_toggled.connect(self._toggle_graph)
        self._trace = TraceTable()
        tables = QSplitter(Qt.Vertical)
        self._views = (
            make_view(self._ids, (100, 115, 60, 70, 75, 80, 85, 60, 205)),
            make_view(self._trace, (85, 85, 125, 70, 60, 210)),
        )
        make_expandable(self._views[0], self._ids)
        tables.addWidget(self._views[0])
        tables.addWidget(self._build_lower_part())
        tables.setSizes([1000, 1000])
        self._decoder: LiveDecoder | None = None

        self.database_editor = DatabaseEditor()
        self.database_choice = DatabaseChoice(lambda: self.database_editor.document)
        self.database_choice.failed.connect(
            lambda error: QMessageBox.warning(self, "Decode with", error)
        )
        self.recorder = Recorder(self._traffic, lambda: self.database_choice.document)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(16, 14, 16, 16)
        layout.setSpacing(12)
        layout.addLayout(self._build_connection_row())
        layout.addLayout(self._build_state_row())
        layout.addLayout(self._build_figures_row())
        layout.addLayout(self._build_view_row())
        layout.addWidget(tables, 1)
        self.log_viewer = LogViewer(lambda: self.database_editor.document)
        self.send_tab = SendTab(lambda: self.database_editor.document, self._traffic)
        self.send_tab.repeating_changed.connect(self._show_repeating)
        self.device_settings = DeviceSettings()
        self.device_settings.busy_changed.connect(self._update_controls)
        self.device_settings.adapters_changed.connect(self._list_ports)
        self.pages = QStackedWidget()
        central = QWidget()
        central_layout = QHBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)
        central_layout.addWidget(
            self._build_sidebar(
                ("Monitor", "monitor", body),
                ("Send", "send", self.send_tab),
                ("Database editor", "database", self.database_editor),
                ("Log viewer", "logs", self.log_viewer),
                ("Device settings", "device", self.device_settings),
            )
        )
        central_layout.addWidget(self.pages, 1)
        self.database_editor.title_changed.connect(self._show_database_title)
        self.database_editor.title_changed.emit("New database")
        self.setCentralWidget(central)
        # Below every tab: the load matters most while sending or while another tab shows.
        self._load_label = QLabel(NO_BUS_LOAD)
        self._load_label.setToolTip(LOAD_HINT)
        self.statusBar().setSizeGripEnabled(False)
        self.statusBar().addPermanentWidget(self._load_label)

        self._port.setFocus()
        self._list_ports()
        self._update_controls()
        self._follow_database()
        self._refresh_count = 0
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh)
        self._timer.start(REFRESH_PERIOD_MS)

    def _build_sidebar(self, *pages: tuple[str, str, QWidget]) -> QFrame:
        sidebar = QFrame()
        sidebar.setFixedWidth(SIDEBAR_WIDTH_PX)
        set_kind(sidebar, "sidebar")
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(10, 14, 10, 14)
        layout.setSpacing(4)
        self.page_buttons = QButtonGroup(self)
        for i, (text, icon, page) in enumerate(pages):
            self.pages.addWidget(page)
            button = QToolButton(text=text, checkable=True)
            button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            button.setShortcut(QKeySequence(f"Ctrl+{i + 1}"))
            button.setToolTip(f"{text} (Ctrl+{i + 1})")
            # Not on click: the focus frame would look like a second selected page.
            button.setFocusPolicy(Qt.TabFocus)
            set_kind(button, "nav")
            set_icon(button, icon)
            self.page_buttons.addButton(button, i)
            layout.addWidget(button)
        layout.addStretch()
        self.page_buttons.idClicked.connect(self.pages.setCurrentIndex)
        self.pages.currentChanged.connect(lambda i: self.page_buttons.button(i).setChecked(True))
        self.page_buttons.button(0).setChecked(True)
        return sidebar

    def _build_state_row(self) -> QHBoxLayout:
        self._state_dot = QLabel("●")
        set_kind(self._state_dot, "muted")
        self._state_label = QLabel("Disconnected")
        self._state_label.setWordWrap(True)
        row = QHBoxLayout()
        row.addWidget(self._state_dot)
        row.addWidget(self._state_label, 1)
        row.addWidget(self.recorder)
        return row

    def _build_figures_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(12)
        figures = []
        for caption, hint in (
            ("Frames/s", ""),
            ("Bus load", LOAD_HINT),
            ("Bus state", NO_BUS_STATE),
            ("IDs seen", ""),
            ("Errors", ERRORS_HINT),
        ):
            card = QFrame()
            card.setToolTip(hint)
            set_kind(card, "card")
            layout = QVBoxLayout(card)
            layout.setContentsMargins(14, 8, 14, 8)
            layout.setSpacing(0)
            caption_label, figure = QLabel(caption), QLabel("0")
            set_kind(caption_label, "muted")
            set_kind(figure, "figure")
            layout.addWidget(caption_label)
            layout.addWidget(figure)
            row.addWidget(card, 1)
            figures.append(figure)
        (
            self._rate_figure,
            self._load_figure,
            self._bus_figure,
            self._ids_figure,
            self._errors_figure,
        ) = figures
        self._bus_figure.setText("—")
        return row

    def _build_connection_row(self) -> QHBoxLayout:
        self._port = QComboBox()
        self._port.setMinimumWidth(280)
        self._port.currentIndexChanged.connect(self._update_controls)
        self._rescan = QToolButton(text="Rescan")
        self._rescan.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        set_icon(self._rescan, "rescan")
        self._rescan.setToolTip(
            "Look for newly connected adapters.\n"
            "Kvaser and PEAK adapters need the manufacturer's driver."
        )
        self._rescan.clicked.connect(self._list_ports)
        self._bitrate = QComboBox()
        for bitrate in BITRATE_COMMANDS:
            self._bitrate.addItem(format_bitrate(bitrate), bitrate)
        self._bitrate.setCurrentIndex(self._bitrate.findData(DEFAULT_BITRATE))
        self._data_bitrate = QComboBox()
        for bitrate in DATA_BITRATE_COMMANDS:
            self._data_bitrate.addItem(format_bitrate(bitrate), bitrate)
        self._mode = QComboBox()
        for i, mode in enumerate(Mode):
            self._mode.addItem(mode.value, mode)
            self._mode.setItemData(i, MODE_HINTS[mode], Qt.ToolTipRole)
        self._connect = QPushButton("Connect")
        set_kind(self._connect, "primary")
        self._connect.clicked.connect(self._toggle_connection)
        self._autodetect = Autodetect()
        self._autodetect.state_changed.connect(self._show_detection_state)

        row = QHBoxLayout()
        row.setSpacing(10)
        for text, widget in (
            ("Adapter", self._port),
            ("", self._rescan),
            ("Bitrate", self._bitrate),
            ("FD data", self._data_bitrate),
            ("Mode", self._mode),
        ):
            label = QLabel(text)
            set_kind(label, "muted")
            label.setBuddy(widget)
            field = QVBoxLayout()
            field.setSpacing(4)
            field.addWidget(label)
            field.addWidget(widget)
            row.addLayout(field)
            if widget is self._data_bitrate:
                row.addWidget(self._autodetect, 0, Qt.AlignBottom)
        row.addStretch()
        row.addWidget(self._connect, 0, Qt.AlignBottom)
        return row

    def _build_lower_part(self) -> QWidget:
        self._lower_pages = QStackedWidget()
        self._lower_buttons = QButtonGroup(self)
        self._span = QComboBox()
        self._span.addItems(SPANS_S)
        self._span.setCurrentText(DEFAULT_SPAN)
        self._span.currentTextChanged.connect(self._graphs.set_span)
        self._graph_layout = QComboBox()
        self._graph_layout.addItems(LAYOUTS)
        self._graph_layout.setToolTip(
            "One graph is for signals of a similar size: a small one looks flat beside a large one."
        )
        self._graph_layout.currentTextChanged.connect(self._graphs.set_layout)
        self._rescale = QToolButton(text="Rescale")
        self._rescale.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        set_icon(self._rescale, "rescale")
        self._rescale.setToolTip(
            "Fit the graphs to their signals again, after a zoom or a move.\n"
            "Pause first (F5): live graphs always fit."
        )
        self._rescale.clicked.connect(self._graphs.rescale)
        self._remove_graphs = QToolButton(text="Remove all")
        self._remove_graphs.setToolTip("Remove every graph")
        self._remove_graphs.clicked.connect(self._remove_all_graphs)
        span_label = QLabel("Show the last")
        set_kind(span_label, "muted")
        graph_controls = (
            self._graph_layout,
            span_label,
            self._span,
            self._rescale,
            self._remove_graphs,
        )

        bar = QHBoxLayout()
        for i, (text, hint, page) in enumerate(
            (
                ("Graphs", "The signals picked in the table above", self._graphs),
                ("All frames", "Every frame in order, newest first", self._views[1]),
            )
        ):
            button = QToolButton(text=text, checkable=True)
            button.setToolTip(hint)
            self._lower_buttons.addButton(button, i)
            self._lower_pages.addWidget(page)
            bar.addWidget(button)
        bar.addStretch()
        for widget in graph_controls:
            bar.addWidget(widget)
        self._lower_buttons.idClicked.connect(self._lower_pages.setCurrentIndex)
        self._lower_buttons.button(0).setChecked(True)
        self._lower_pages.currentChanged.connect(
            lambda i: [widget.setVisible(i == 0) for widget in graph_controls]
        )

        part = QWidget()
        layout = QVBoxLayout(part)
        layout.setContentsMargins(0, 6, 0, 0)
        layout.setSpacing(8)
        layout.addLayout(bar)
        layout.addWidget(self._lower_pages, 1)
        return part

    def _toggle_graph(self, key: SignalKey) -> None:
        self._graphs.toggle(key, [*self._frames, *self._waiting])
        self._lower_buttons.button(0).click()
        self._show_ids()

    def _remove_all_graphs(self) -> None:
        self._graphs.remove_all()
        self._show_ids()

    def _build_view_row(self) -> QHBoxLayout:
        self._filter_edit = QLineEdit()
        self._filter_edit.setPlaceholderText("Show only these IDs, in hex: 123, 200-2FF")
        self._filter_edit.setClearButtonEnabled(True)
        self._filter_edit.textChanged.connect(self._apply_filter)
        self._filter_error = QLabel()
        set_kind(self._filter_error, "error")
        self._pause = QAction("Pause", self, checkable=True, shortcut=QKeySequence("F5"))
        self._pause.setToolTip(
            "Freeze the tables and the graphs, to zoom and move them (F5). Reception continues."
        )
        clear = QAction("Clear", self, shortcut=QKeySequence("Ctrl+L"))
        clear.setToolTip("Empty the tables, the graphs and the counts (Ctrl+L)")
        clear.triggered.connect(self._clear)

        row = QHBoxLayout()
        row.addWidget(self._filter_edit, 1)
        row.addWidget(self._filter_error)
        label = QLabel("Decode with")
        set_kind(label, "muted")
        row.addWidget(label)
        row.addWidget(self.database_choice)
        set_icon(self._pause, "pause")
        set_icon(clear, "clear")
        for action in (self.recorder.action, self._pause, clear):
            self.addAction(action)
            button = QToolButton()
            button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            button.setDefaultAction(action)
            row.addWidget(button)
        return row

    def _list_ports(self) -> None:
        selected = self._port.currentData()
        self._port.clear()
        adapters = list_vendor_adapters()
        for adapter in adapters:
            if not adapter.is_virtual:
                self._port.addItem(adapter.label, adapter)
        for name, description in list_adapter_ports():
            label = description if name in description else f"{name}: {description}"
            self._port.addItem(label, name)
        # After the serial ports, so that one is never preselected instead of an adapter.
        for adapter in adapters:
            if adapter.is_virtual:
                self._port.addItem(adapter.label, adapter)
        self._port.addItem("Simulated bus", SIMULATED)
        self._port.addItem("Simulated bus, full load", SIMULATED_FULL)
        items = [self._port.itemData(i) for i in range(self._port.count())]
        self._port.setCurrentIndex(items.index(selected) if selected in items else 0)

    def _is_active(self) -> bool:
        return self._session is not None and self._session.state in (
            SessionState.CONNECTING,
            SessionState.CONNECTED,
        )

    def _is_connected(self) -> bool:
        return self._session is not None and self._session.state is SessionState.CONNECTED

    def _update_controls(self) -> None:
        is_active = self._is_active()
        is_busy = self.device_settings.is_busy
        is_detecting = self._autodetect.is_running
        is_simulated = self._port.currentData() in (SIMULATED, SIMULATED_FULL)
        for widget in (self._port, self._rescan):
            widget.setEnabled(not is_active and not is_busy and not is_detecting)
        for widget in (self._bitrate, self._data_bitrate, self._mode):
            widget.setEnabled(not is_active and not is_simulated and not is_detecting)
        adapter = self._port.currentData()
        is_vendor = isinstance(adapter, VendorAdapter)
        if is_vendor and not adapter.supports_fd:
            self._data_bitrate.setEnabled(False)
        # A mode that becomes unavailable stays selected and is refused on connecting: switching
        # from listen-only to normal must be the user's choice.
        for i, mode in enumerate(Mode):
            is_supported = not is_vendor or mode in adapter.modes
            self._mode.model().item(i).setEnabled(is_supported)
        self._connect.setText("Disconnect" if is_active else "Connect")
        self._connect.setEnabled(not is_busy and not is_detecting)
        is_ours = isinstance(adapter, str) and not is_simulated
        self._autodetect.port_name = adapter if is_ours else None
        self._autodetect.setEnabled(is_detecting or (is_ours and not is_active and not is_busy))
        self.device_settings.set_port_taken(is_detecting)
        self.device_settings.set_adapter(adapter if is_ours else None, self._port.currentText())

    def _show_detection_state(self) -> None:
        detection = self._autodetect
        if not detection.is_running:
            self._show_detected()
        self._update_controls()

    def _show_detected(self) -> None:
        detection = self._autodetect
        found = detection.found
        kind = "muted"
        if detection.was_stopped:
            text = "Autodetect cancelled."
        elif detection.error:
            text, kind = detection.error, "error"
        elif isinstance(found, NothingHeard):
            text, kind = NOTHING_HEARD[found], "error"
        else:
            self._bitrate.setCurrentIndex(self._bitrate.findData(found.bitrate))
            text, kind = f"Found {format_bitrate(found.bitrate)}", "success"
            if found.data_bitrate is None:
                current = format_bitrate(self._data_bitrate.currentData())
                text += f". No fast CAN FD frames heard, so FD data stays at {current}."
            else:
                self._data_bitrate.setCurrentIndex(self._data_bitrate.findData(found.data_bitrate))
                text += f", FD data {format_bitrate(found.data_bitrate)}."
        self._state_label.setText(text)
        set_kind(self._state_dot, kind)

    def _toggle_connection(self) -> None:
        if self._is_active():
            # The refresh timer sees the end: waiting here could freeze the window.
            self._session.request_stop()
            self._connect.setEnabled(False)
            return
        port = self._port.currentData()
        if port in (SIMULATED, SIMULATED_FULL):
            settings = SIMULATED_SETTINGS
            open_bus = partial(SimulatedBus, is_full_load=port == SIMULATED_FULL)
        else:
            settings = BusSettings(
                self._bitrate.currentData(),
                self._data_bitrate.currentData(),
                self._mode.currentData(),
            )
            open_port = open_vendor_bus if isinstance(port, VendorAdapter) else open_slcan_bus
            open_bus = partial(open_port, port, settings)
        self._clear()
        self._pause.setChecked(False)
        start_s = time.time()
        for part in (self._ids, self._trace, self._graphs):
            part.start_s = start_s
        self.send_tab.set_simulated(port in (SIMULATED, SIMULATED_FULL))
        self._session = Session(open_bus, self._traffic, settings)

    def _refresh(self) -> None:
        self._show_state()
        self._autodetect.refresh()
        if self._autodetect.is_running and self._autodetect.trying_bitrate:
            bitrate = format_bitrate(self._autodetect.trying_bitrate)
            self._state_label.setText(f"Listening at {bitrate}…")
        self._show_rate()
        self.recorder.refresh(self._is_connected())
        self.send_tab.refresh(self._session, self._load_figure.text())
        self.device_settings.refresh(self._session)
        self._follow_database()
        frames, self._seen_total = self._traffic.frames_since(self._seen_total)
        self._waiting.extend(frames)
        if self._session:
            settings = self._session.settings
            for frame in frames:
                self._busy_s += frame_time_s(frame, settings.bitrate, settings.data_bitrate)
        self._graphs.record(frames)
        if not self._pause.isChecked():
            self._show_traffic()
        self._refresh_count += 1
        if self._refresh_count % REFRESHES_PER_GRAPH_DRAW == 0:
            self._graphs.refresh(is_live=self._is_active() and not self._pause.isChecked())
            self._rescale.setEnabled(self._graphs.can_rescale)

    def _follow_database(self) -> None:
        document = self.database_choice.document
        if self._decoder and self._decoder.is_current(document):
            return
        self._decoder = LiveDecoder(document)
        self._graphs.set_decoder(self._decoder, [*self._frames, *self._waiting])
        for view in self._views:
            table = view.model()
            table.set_decoder(self._decoder)
            for header in DATABASE_HEADERS:
                view.setColumnHidden(table.HEADERS.index(header), self._decoder.is_empty)
            view.viewport().update()

    def _show_traffic(self) -> None:
        if self._waiting:
            frames = list(self._waiting)
            self._waiting.clear()
            self._frames.extend(frames)
            self._summaries = self._traffic.summaries()
            self._ids.note(frames)
            self._trace.prepend([f for f in frames if self._filter.accepts(f.can_id)])
            self._show_ids()

    def _show_ids(self) -> None:
        self._ids_figure.setText(
            f"{len({(s.latest.can_id, s.latest.is_extended) for s in self._summaries}):,}"
        )
        self._ids.set_rows([s for s in self._summaries if self._filter.accepts(s.latest.can_id)])

    def _show_state(self) -> None:
        if self._session is None:
            return
        self._show_health()
        state = self._session.state
        problem = ""
        if state is SessionState.CONNECTED and self._session.health:
            problem = self._session.health.problem
        if (state, problem) == self._shown_state:
            return
        self._shown_state = (state, problem)
        text = state.value
        if state is SessionState.FAILED:
            text = self._session.error
        elif state in (SessionState.CONNECTING, SessionState.CONNECTED):
            text = f"{state.value}: {self._port.currentText()}"
        self._state_label.setText(f"{text}. {problem}" if problem else text)
        set_kind(self._state_dot, "error" if problem else STATE_KINDS.get(state, "muted"))
        self._update_controls()

    def _show_health(self) -> None:
        health = self._session.health if self._is_connected() else None
        if health is self._shown_health:
            return
        self._shown_health = health
        text, hint, kind = "—", NO_BUS_STATE, "figure"
        if health:
            text = BUS_STATE_NAMES[health.state]
            hint = (
                f"{BUS_STATE_HINTS[health.state]}\n"
                f"Transmit error count: {health.tx_errors}. Receive: {health.rx_errors}."
            )
            kind = "figure" if health.state is BusState.OK else "figure-error"
        self._bus_figure.setText(text)
        self._bus_figure.parentWidget().setToolTip(hint)
        set_kind(self._bus_figure, kind)

    def _show_rate(self) -> None:
        start_s, start_total = self._rate_start
        elapsed_s = time.monotonic() - start_s
        if elapsed_s < 1:
            return
        total = self._traffic.total
        self._rate_start = (time.monotonic(), total)
        self._rate_figure.setText(f"{(total - start_total) / elapsed_s:,.0f}")
        # The simulated bus can go over, and rounding too.
        load = f"{min(1.0, self._busy_s / elapsed_s):.0%}"
        self._load_figure.setText(load)
        self._load_label.setText(f"Bus load: {load}" if self._is_active() else NO_BUS_LOAD)
        self._busy_s = 0.0
        errors = self._session.malformed_count if self._session else 0
        health = self._session.health if self._session else None
        if health:
            errors += health.lost_count
        self._errors_figure.setText(f"{errors:,}")
        set_kind(self._errors_figure, "figure-error" if errors else "figure")

    def _apply_filter(self, text: str) -> None:
        try:
            self._filter = parse_id_filter(text)
        except ValueError as error:
            self._filter_error.setText(str(error))
            return
        self._filter_error.clear()
        self._trace.clear()
        self._trace.prepend([f for f in self._frames if self._filter.accepts(f.can_id)])
        self._show_ids()

    def _clear(self) -> None:
        self._traffic.clear()
        self._seen_total = self._traffic.total
        self._frames.clear()
        self._waiting.clear()
        self._graphs.clear()
        self._summaries = []
        self._trace.clear()
        self._ids.forget_values()
        self._show_ids()

    def _show_repeating(self, count: int) -> None:
        """Beside the tab's name, because it goes on while another tab shows."""
        button = self.page_buttons.button(self.pages.indexOf(self.send_tab))
        button.setText(f"Send ({count})" if count else "Send")

    def _show_database_title(self, title: str) -> None:
        """The file name goes in the window title; the sidebar only says whether it's unsaved."""
        is_modified = title.endswith(" *")
        index = self.pages.indexOf(self.database_editor)
        text = "Database editor *" if is_modified else "Database editor"
        self.page_buttons.button(index).setText(text)
        self.setWindowTitle(f"CAN Monitor — {title}")
        for tab in (self, self.send_tab, self.log_viewer):
            tab.database_choice.show_editor_name()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.device_settings.is_flashing:
            QMessageBox.information(
                self, "Update in progress", "Wait until the adapter's firmware is updated."
            )
            event.ignore()
            return
        if not (
            self.recorder.confirm_discard()
            and self.database_editor.confirm_discard()
            and self.send_tab.setup_menu.confirm_discard(is_closing=True)
        ):
            event.ignore()
            return
        self._autodetect.stop_and_wait()
        if self._session:
            self._session.stop()
        self.recorder.close_recording()
        super().closeEvent(event)
