import time
from collections import deque
from functools import partial

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QCloseEvent, QKeySequence
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QSplitter,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from can_monitor.buses.bus import BusSettings, Mode
from can_monitor.buses.simulated import SimulatedBus
from can_monitor.buses.slcan import (
    BITRATE_COMMANDS,
    DATA_BITRATE_COMMANDS,
    list_adapter_ports,
    open_slcan_bus,
)
from can_monitor.core.frame import Frame
from can_monitor.core.id_filter import IdFilter, parse_id_filter
from can_monitor.core.session import Session, SessionState
from can_monitor.core.traffic import TRACE_MAX_FRAMES, IdSummary, Traffic
from can_monitor.ui.database_editor import DatabaseEditor
from can_monitor.ui.log_viewer import LogViewer
from can_monitor.ui.tables import IdTable, TraceTable, make_view

REFRESH_PERIOD_MS = 40
DEFAULT_BITRATE = 500_000
SIMULATED = "simulated"
SIMULATED_FULL = "simulated-full"
MODE_HINTS = {
    Mode.LISTEN_ONLY: "Receives without ever driving the bus, so a wrong bitrate can't disturb it.",
    Mode.NORMAL: "Takes part in the bus: acknowledges the frames it receives.",
    Mode.LOOPBACK: "The adapter only hears itself. Nothing reaches the bus.",
}


def format_bitrate(bitrate: int) -> str:
    return f"{bitrate / 1e6:g} Mbit/s" if bitrate >= 1_000_000 else f"{bitrate / 1e3:g} kbit/s"


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("CAN Monitor")
        self.resize(1100, 800)
        self._traffic = Traffic()
        self._session: Session | None = None
        self._shown_state: SessionState | None = None
        self._filter = IdFilter()
        self._seen_total = 0
        # What the tables show before filtering, so that the filter also works while paused.
        self._frames: deque[Frame] = deque(maxlen=TRACE_MAX_FRAMES)
        self._summaries: list[IdSummary] = []
        self._rate_start = (time.monotonic(), 0)

        self._ids = IdTable()
        self._trace = TraceTable()
        tables = QSplitter(Qt.Vertical)
        tables.addWidget(make_view(self._ids, (100, 110, 90, 100, 70)))
        tables.addWidget(make_view(self._trace, (100, 100, 110, 70)))

        body = QWidget()
        layout = QVBoxLayout(body)
        layout.addLayout(self._build_connection_row())
        layout.addLayout(self._build_view_row())
        layout.addWidget(tables, 1)
        self.database_editor = DatabaseEditor()
        self._tabs = QTabWidget()
        self._tabs.setDocumentMode(True)
        self._tabs.addTab(body, "Monitor")
        self._tabs.addTab(self.database_editor, "Database editor")
        self.log_viewer = LogViewer(lambda: self.database_editor.document)
        self._tabs.addTab(self.log_viewer, "Log viewer")
        self.database_editor.title_changed.connect(self._show_database_title)
        self.database_editor.title_changed.emit("New database")
        self.setCentralWidget(self._tabs)

        self._state_label = QLabel("Disconnected")
        self._rate_label = QLabel()
        self.statusBar().addWidget(self._state_label, 1)
        self.statusBar().addPermanentWidget(self._rate_label)

        self._list_ports()
        self._update_controls()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh)
        self._timer.start(REFRESH_PERIOD_MS)

    def _build_connection_row(self) -> QHBoxLayout:
        self._port = QComboBox()
        self._port.setMinimumWidth(280)
        self._port.currentIndexChanged.connect(self._update_controls)
        self._rescan = QToolButton(text="Rescan")
        self._rescan.setToolTip("Look for newly connected adapters")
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
        self._connect.clicked.connect(self._toggle_connection)

        row = QHBoxLayout()
        for label, widget in (
            ("Adapter", self._port),
            ("", self._rescan),
            ("Bitrate", self._bitrate),
            ("FD data", self._data_bitrate),
            ("Mode", self._mode),
        ):
            if label:
                row.addWidget(QLabel(label))
            row.addWidget(widget)
        row.addStretch()
        row.addWidget(self._connect)
        return row

    def _build_view_row(self) -> QHBoxLayout:
        self._filter_edit = QLineEdit()
        self._filter_edit.setPlaceholderText("Show only these IDs, in hex: 123, 200-2FF")
        self._filter_edit.setClearButtonEnabled(True)
        self._filter_edit.textChanged.connect(self._apply_filter)
        self._filter_error = QLabel()
        self._pause = QAction("Pause", self, checkable=True, shortcut=QKeySequence("F5"))
        self._pause.setToolTip("Freeze the tables (F5). Reception continues.")
        clear = QAction("Clear", self, shortcut=QKeySequence("Ctrl+L"))
        clear.setToolTip("Empty both tables and the counts (Ctrl+L)")
        clear.triggered.connect(self._clear)

        row = QHBoxLayout()
        row.addWidget(QLabel("Filter"))
        row.addWidget(self._filter_edit, 1)
        row.addWidget(self._filter_error)
        for action in (self._pause, clear):
            self.addAction(action)
            button = QToolButton()
            button.setDefaultAction(action)
            row.addWidget(button)
        return row

    def _list_ports(self) -> None:
        selected = self._port.currentData()
        self._port.clear()
        for name, description in list_adapter_ports():
            label = description if name in description else f"{name}: {description}"
            self._port.addItem(label, name)
        self._port.addItem("Simulated bus", SIMULATED)
        self._port.addItem("Simulated bus, full load", SIMULATED_FULL)
        self._port.setCurrentIndex(max(0, self._port.findData(selected)))

    def _is_active(self) -> bool:
        return self._session is not None and self._session.state in (
            SessionState.CONNECTING,
            SessionState.CONNECTED,
        )

    def _update_controls(self) -> None:
        is_active = self._is_active()
        is_simulated = self._port.currentData() in (SIMULATED, SIMULATED_FULL)
        for widget in (self._port, self._rescan):
            widget.setEnabled(not is_active)
        for widget in (self._bitrate, self._data_bitrate, self._mode):
            widget.setEnabled(not is_active and not is_simulated)
        self._connect.setText("Disconnect" if is_active else "Connect")
        self._connect.setEnabled(True)

    def _toggle_connection(self) -> None:
        if self._is_active():
            # The refresh timer sees the end: waiting here could freeze the window.
            self._session.request_stop()
            self._connect.setEnabled(False)
            return
        port = self._port.currentData()
        if port in (SIMULATED, SIMULATED_FULL):
            open_bus = partial(SimulatedBus, is_full_load=port == SIMULATED_FULL)
        else:
            settings = BusSettings(
                self._bitrate.currentData(),
                self._data_bitrate.currentData(),
                self._mode.currentData(),
            )
            open_bus = partial(open_slcan_bus, port, settings)
        self._clear()
        self._pause.setChecked(False)
        self._trace.start_s = time.time()
        self._session = Session(open_bus, self._traffic)

    def _refresh(self) -> None:
        self._show_state()
        self._show_rate()
        if not self._pause.isChecked():
            self._show_traffic()

    def _show_traffic(self) -> None:
        frames, self._seen_total = self._traffic.frames_since(self._seen_total)
        if frames:
            self._frames.extend(frames)
            self._summaries = self._traffic.summaries()
            self._trace.prepend([f for f in frames if self._filter.accepts(f.can_id)])
            self._show_ids()

    def _show_ids(self) -> None:
        self._ids.set_rows([s for s in self._summaries if self._filter.accepts(s.latest.can_id)])

    def _show_state(self) -> None:
        if self._session is None or self._session.state is self._shown_state:
            return
        state = self._shown_state = self._session.state
        text = state.value
        if state is SessionState.FAILED:
            text = self._session.error
        elif state in (SessionState.CONNECTING, SessionState.CONNECTED):
            text = f"{state.value}: {self._port.currentText()}"
        self._state_label.setText(text)
        self._update_controls()

    def _show_rate(self) -> None:
        start_s, start_total = self._rate_start
        elapsed_s = time.monotonic() - start_s
        if elapsed_s < 1:
            return
        total = self._traffic.total
        self._rate_start = (time.monotonic(), total)
        text = f"{(total - start_total) / elapsed_s:,.0f} frames/s"
        malformed = self._session.malformed_count if self._session else 0
        if malformed:
            text += f"   |   {malformed:,} unreadable lines"
        self._rate_label.setText(text)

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
        self._summaries = []
        self._trace.clear()
        self._show_ids()

    def _show_database_title(self, title: str) -> None:
        """The file name goes in the window title; the tab only says whether it's unsaved."""
        is_modified = title.endswith(" *")
        self._tabs.setTabText(1, "Database editor *" if is_modified else "Database editor")
        self.setWindowTitle(f"CAN Monitor — {title}")

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self.database_editor.confirm_discard():
            event.ignore()
            return
        if self._session:
            self._session.stop()
        super().closeEvent(event)
