"""The Send tab: frames to send once or repeatedly, with their signals when a DBC file has them."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from itertools import count

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QSplitter,
    QStackedWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from can_monitor.core.frame import Frame
from can_monitor.core.send_setup import MAX_PERIOD_MS, SavedMessage, SendSetup
from can_monitor.core.sender import FrameSource, Sender
from can_monitor.core.session import Session, SessionState
from can_monitor.core.traffic import Traffic
from can_monitor.database.document import Document
from can_monitor.database.fields import MAX_CAN_ID, MESSAGE_LENGTHS, parse_integer
from can_monitor.database.live import (
    DEFAULT_CYCLE_MS,
    LiveDecoder,
    MessageTemplate,
    SignalInput,
    frame_key,
)
from can_monitor.ui.checks_page import ChecksPage
from can_monitor.ui.database_choice import DatabaseChoice
from can_monitor.ui.faults_page import FaultsPage
from can_monitor.ui.load_test import MAX_CLASSIC_BYTES, MAX_STANDARD_ID, LoadTest
from can_monitor.ui.replay_page import ReplayPage
from can_monitor.ui.setup_menu import SetupMenu
from can_monitor.ui.tables import format_id, format_kind, make_editor_table
from can_monitor.ui.theme import fixed_font, set_icon, set_kind

HEADERS = ("ID", "Message", "Type", "Data", "Random", "Repeat", "Every (ms)", "Sent", "")
ID, MESSAGE, TYPE, DATA, RANDOM, REPEAT, PERIOD, SENT, SEND = range(len(HEADERS))
SIGNAL_HEADERS = ("Signal", "Value", "Unit", "Range")
NOT_CONNECTED = "Not connected. Connect in the Monitor tab to send."
LISTEN_ONLY = (
    "Listen only never sends. To send, disconnect in the Monitor tab and choose Normal mode."
)


def parse_data(text: str, is_fd: bool) -> bytes:
    """Raises ValueError with a message for the user."""
    try:
        data = bytes.fromhex(text)
    except ValueError:
        raise ValueError("Write the data as pairs of hex digits, such as 01 A0 FF.") from None
    if not is_fd and len(data) > MAX_CLASSIC_BYTES:
        raise ValueError("A classic CAN frame holds 8 bytes at most.")
    if len(data) not in MESSAGE_LENGTHS:
        raise ValueError("CAN FD allows 0 to 8, 12, 16, 20, 24, 32, 48 or 64 bytes.")
    return data


def format_data(data: bytes) -> str:
    return data.hex(" ").upper()


@dataclass
class _Entry:
    key: int
    frame: Frame
    period_ms: int
    is_repeating: bool = False
    is_random: bool = False


class SendTab(QWidget):
    """Nothing is sent without a click: connecting sends nothing, and disconnecting ends every
    repeat, so that none starts again by itself."""

    repeating_changed = Signal(int)

    def __init__(self, editor_document: Callable[[], Document], traffic: Traffic) -> None:
        super().__init__()
        self._entries: list[_Entry] = []
        self._keys = count()
        self._sender: Sender | None = None
        self._decoder: LiveDecoder | None = None
        self._shown_inputs: tuple | None = None
        self._is_random_allowed = False
        """The user said yes to random values on this connection."""

        self._from_node = self._button("From node…", "add", self._show_nodes)
        self._from_node.setToolTip(
            "Add every message a node of the DBC file sends, to stand in for it"
        )
        self._node_menu = QMenu(self)
        from_database = self._button("From database…", "add", self._add_from_database)
        from_database.setToolTip("Add a message of the DBC file, with its signals")
        raw = self._button("Raw message…", "add", self._add_raw)
        raw.setToolTip("Add a message from its ID and its bytes")
        remove = self._button("Remove", "clear", self._remove)
        remove.setToolTip("Remove the selected messages")
        self._randomize_all = self._button("Randomize all", "random", self._toggle_all_random)
        self._randomize_all.setToolTip(
            "Give every message new random values each time it is sent, within the ranges of the "
            "DBC file"
        )
        self._start_all = self._button("Start all", "start", self._repeat_all)
        self._start_all.setToolTip("Repeat every message of the list, each at its own period")
        self._stop_all = self._button("Stop all", "stop", self.stop_all)
        self._stop_all.setToolTip(
            "Stop every repeating message, the replay, the faults and the load test"
        )
        self.database_choice = DatabaseChoice(editor_document)
        self.database_choice.failed.connect(
            lambda error: QMessageBox.warning(self, "Decode with", error)
        )
        label = QLabel("Decode with")
        set_kind(label, "muted")
        self.setup_menu = SetupMenu(self.setup, self.load_setup)
        bar = QHBoxLayout()
        bar.addWidget(self.setup_menu)
        for widget in (self._from_node, from_database, raw, remove):
            bar.addWidget(widget)
        bar.addStretch()
        for widget in (label, self.database_choice):
            bar.addWidget(widget)

        self._state = QLabel(NOT_CONNECTED)
        self._state.setWordWrap(True)
        set_kind(self._state, "muted")
        self._error = QLabel()
        self._error.setWordWrap(True)
        set_kind(self._error, "error")
        state_bar = QHBoxLayout()
        state_bar.addWidget(self._state, 1)
        for widget in (self._randomize_all, self._start_all, self._stop_all):
            state_bar.addWidget(widget)

        self._table = make_editor_table(HEADERS, (100, 190, 90, 260, 75, 65, 90, 80))
        self._table.itemChanged.connect(self._item_changed)
        self._table.itemSelectionChanged.connect(self._show_signals)
        self._signals_title = QLabel()
        set_kind(self._signals_title, "heading")
        self._signals = make_editor_table(SIGNAL_HEADERS, (260, 200, 100))
        self._signals.setSelectionMode(QAbstractItemView.NoSelection)
        self._signals.setFocusPolicy(Qt.NoFocus)
        lower = QWidget()
        lower_layout = QVBoxLayout(lower)
        lower_layout.setContentsMargins(0, 6, 0, 0)
        lower_layout.setSpacing(8)
        signals = QWidget()
        signals_layout = QVBoxLayout(signals)
        signals_layout.setContentsMargins(0, 0, 0, 0)
        signals_layout.addWidget(self._signals_title)
        signals_layout.addWidget(self._signals, 1)
        self.load_test = LoadTest()
        self.load_test.toggled.connect(self._update_controls)
        self.replay = ReplayPage(
            lambda: [entry.frame for entry in self._entries if entry.is_repeating]
        )
        self.replay.toggled.connect(self._update_controls)
        self.faults = FaultsPage(
            lambda: [entry.frame for entry in self._entries] + self.replay.messages
        )
        self.faults.active_changed.connect(self._show_fault_count)
        self.checks = ChecksPage(self.faults, traffic)
        pages = QStackedWidget()
        self._page_buttons = QButtonGroup(self)
        page_bar = QHBoxLayout()
        for i, (text, page) in enumerate(
            (
                ("Signals", signals),
                ("Replay", self.replay),
                ("Faults", self.faults),
                ("Checks", self.checks),
                ("Load test", self.load_test),
            )
        ):
            button = QToolButton(text=text, checkable=True)
            self._page_buttons.addButton(button, i)
            pages.addWidget(page)
            page_bar.addWidget(button)
            if page is self.faults:
                self._faults_button = button
        page_bar.addStretch()
        self._page_buttons.idClicked.connect(pages.setCurrentIndex)
        self._page_buttons.button(0).setChecked(True)
        lower_layout.addLayout(page_bar)
        lower_layout.addWidget(pages, 1)
        splitter = QSplitter(Qt.Vertical)
        splitter.addWidget(self._table)
        splitter.addWidget(lower)
        splitter.setSizes([1000, 1000])

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 16)
        layout.setSpacing(10)
        layout.addLayout(bar)
        layout.addLayout(state_bar)
        layout.addWidget(self._error)
        layout.addWidget(splitter, 1)
        self._error.hide()
        self.database_choice.changed.connect(self._follow_database)
        self._follow_database()
        self._update_controls()

    def _button(self, text: str, icon: str, slot: Callable) -> QToolButton:
        button = QToolButton(text=text)
        button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        set_icon(button, icon)
        button.clicked.connect(lambda: slot())
        return button

    def set_simulated(self, is_simulated: bool) -> None:
        """Of the connection about to open: nothing real can react to what is sent."""
        for page in (self.load_test, self.replay, self.faults):
            page.is_simulated = is_simulated

    def refresh(self, session: Session | None, bus_load: str) -> None:
        is_connected = session is not None and session.state is SessionState.CONNECTED
        sender = session.sender if is_connected else None
        if sender is not self._sender:
            self._end_repeats()
            self._sender = sender
            self._is_random_allowed = False
            self.load_test.set_connection(sender, session.settings if sender else None)
            bus = session.bus if sender else None
            self.replay.set_connection(sender, bus is not None and bus.can_send_fd)
            self.faults.set_connection(sender)
            self.checks.set_connection()
            self._update_controls()
        self.replay.refresh()
        self.checks.refresh()
        self.faults.refresh()
        if not self.isVisible():
            return
        state, kind = NOT_CONNECTED, "muted"
        if is_connected:
            state = session.send_problem or ("Ready to send." if sender else LISTEN_ONLY)
            kind = "success" if state == "Ready to send." else "error"
        if state != self._state.text():
            self._state.setText(state)
            set_kind(self._state, kind)
        self.setup_menu.refresh()
        self.load_test.refresh(bus_load)
        if sender:
            for row, entry in enumerate(self._entries):
                self._set_text(row, SENT, f"{sender.counts[entry.key]:,}")
        self._follow_database()

    def _follow_database(self) -> None:
        document = self.database_choice.document
        if self._decoder and self._decoder.is_current(document):
            return
        self._decoder = LiveDecoder(document)
        self.replay.set_decoder(self._decoder)
        self.faults.set_decoder(self._decoder)
        self.checks.set_decoder(self._decoder)
        for row, entry in enumerate(self._entries):
            self._set_text(row, MESSAGE, self._decoder.message_name(entry.frame))
            if entry.is_random:
                if not self._decoder.signal_names(entry.frame):
                    # Its own values were not what the user chose to send: stop instead.
                    entry.is_random = entry.is_repeating = False
                self._apply(entry)
        self._shown_inputs = None
        self._show_signals()
        self._update_controls()

    def _update_controls(self) -> None:
        can_send = self._sender is not None
        repeating = sum(entry.is_repeating for entry in self._entries)
        repeating += self.load_test.is_running + self.replay.is_running
        self._stop_all.setEnabled(repeating > 0)
        self._start_all.setEnabled(
            can_send and not all(entry.is_repeating for entry in self._entries)
        )
        candidates = self._random_candidates()
        self._randomize_all.setEnabled(bool(candidates))
        is_all_random = bool(candidates) and all(entry.is_random for entry in candidates)
        self._randomize_all.setText("Use my values" if is_all_random else "Randomize all")
        with QSignalBlocker(self._table):
            for row, entry in enumerate(self._entries):
                self._table.cellWidget(row, SEND).setEnabled(can_send)
                has_signals = bool(self._decoder.signal_names(entry.frame))
                for column, is_enabled, is_checked in (
                    (REPEAT, can_send, entry.is_repeating),
                    (RANDOM, has_signals, entry.is_random),
                ):
                    item = self._table.item(row, column)
                    flags = item.flags() | Qt.ItemIsEnabled | Qt.ItemIsUserCheckable
                    item.setFlags(flags if is_enabled else flags & ~Qt.ItemIsEnabled)
                    item.setCheckState(Qt.Checked if is_checked else Qt.Unchecked)
                data = self._table.item(row, DATA)
                flags = data.flags() | Qt.ItemIsEditable
                data.setFlags(flags & ~Qt.ItemIsEditable if entry.is_random else flags)
                data.setText(self._data_text(entry))
        self.repeating_changed.emit(repeating)

    def _send_once(self, entry: _Entry) -> None:
        if self._sender and (not entry.is_random or self._allow_random()):
            self._sender.send_once(entry.key, self._source(entry))

    def _source(self, entry: _Entry) -> FrameSource:
        if entry.is_random:
            return partial(self._decoder.random_frame, entry.frame)
        return entry.frame

    @staticmethod
    def _data_text(entry: _Entry) -> str:
        return "Random each time" if entry.is_random else format_data(entry.frame.data)

    def _allow_random(self) -> bool:
        """Asks once per connection. False too when the connection ended meanwhile."""
        sender = self._sender
        if sender and not self._is_random_allowed and not self.load_test.is_simulated:
            answer = QMessageBox.warning(
                self,
                "Send random values?",
                "Devices that listen to these messages will act on random values. Only do this on "
                "a test bench, never on a vehicle or a machine in use.",
                QMessageBox.Ok | QMessageBox.Cancel,
                QMessageBox.Cancel,
            )
            if answer != QMessageBox.Ok or self._sender is not sender:
                return False
            self._is_random_allowed = True
        return sender is not None

    def _apply(self, entry: _Entry) -> None:
        if self._sender is None:
            entry.is_repeating = False
        elif entry.is_repeating:
            self._sender.repeat(entry.key, self._source(entry), entry.period_ms / 1000)
        else:
            self._sender.stop(entry.key)

    def stop_all(self) -> None:
        if self._sender:
            self._sender.stop_all()
        self.load_test.show_stopped()
        self.replay.show_stopped()
        self.faults.show_stopped()
        self._end_repeats()
        self._update_controls()

    def _show_fault_count(self, count: int) -> None:
        """Beside the page's name, because a forgotten fault would be puzzling."""
        self._faults_button.setText(f"Faults ({count})" if count else "Faults")

    def _repeat_all(self) -> None:
        if any(entry.is_random for entry in self._entries) and not self._allow_random():
            return
        for entry in self._entries:
            entry.is_repeating = True
            self._apply(entry)
        self._update_controls()

    def _random_candidates(self) -> list[_Entry]:
        return [entry for entry in self._entries if self._decoder.signal_names(entry.frame)]

    def _toggle_all_random(self) -> None:
        candidates = self._random_candidates()
        is_random = not all(entry.is_random for entry in candidates)
        is_sending = any(entry.is_repeating for entry in candidates)
        if is_random and is_sending and not self._allow_random():
            return
        for entry in candidates:
            entry.is_random = is_random
            self._apply(entry)
        self._update_controls()
        self._show_signals()

    def _end_repeats(self) -> None:
        for entry in self._entries:
            entry.is_repeating = False

    def add(self, frame: Frame, period_ms: int = DEFAULT_CYCLE_MS) -> None:
        self._append(frame, period_ms)
        self._update_controls()
        self._table.selectRow(len(self._entries) - 1)

    def _append(self, frame: Frame, period_ms: int) -> None:
        entry = _Entry(next(self._keys), frame, period_ms)
        self._entries.append(entry)
        row = self._table.rowCount()
        with QSignalBlocker(self._table):
            self._table.insertRow(row)
            texts = (
                format_id(frame),
                self._decoder.message_name(frame),
                format_kind(frame),
                format_data(frame.data),
                "",
                "",
                str(period_ms),
                "0",
            )
            for column, text in enumerate(texts):
                item = QTableWidgetItem(text)
                if column not in (DATA, PERIOD):
                    item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                if column in (ID, DATA):
                    item.setFont(fixed_font())
                self._table.setItem(row, column, item)
            self._table.item(row, DATA).setToolTip("Double-click to edit the bytes")
            self._table.item(row, RANDOM).setToolTip("New random values each time it is sent")
            self._table.item(row, PERIOD).setToolTip("Double-click to change")
            send = QToolButton(text="Send")
            send.setToolTip("Send once")
            # On click too, so that a value still being typed is taken first.
            send.setFocusPolicy(Qt.StrongFocus)
            send.clicked.connect(partial(self._send_once, entry))
            self._table.setCellWidget(row, SEND, send)

    def setup(self) -> SendSetup:
        """What a file keeps. Not what is running: opening it must send nothing."""
        return SendSetup(
            self.database_choice.document.path,
            [SavedMessage(e.frame, e.period_ms, e.is_random) for e in self._entries],
            self.replay.saved(),
            self.faults.saved(),
            self.checks.saved(),
        )

    def load_setup(self, setup: SendSetup) -> list[str]:
        """Replaces everything, and stops what is running. Returns what couldn't be opened."""
        self.stop_all()
        self._show_error("")
        self._remove_rows(set(range(len(self._entries))))
        self.faults.clear()
        self.replay.close_log()
        missing = []
        if setup.database:
            if setup.database.is_file():
                self.database_choice.use_file(setup.database)
            used = self.database_choice.document.path
            if used is None or used.resolve() != setup.database.resolve():
                missing.append(f"The DBC file {setup.database}")
        for message in setup.messages:
            self._append(message.frame, message.period_ms)
            has_signals = bool(self._decoder.signal_names(message.frame))
            self._entries[-1].is_random = message.is_random and has_signals
        for fault in setup.faults:
            self.faults.add(
                _any_frame(fault.can_id, fault.is_extended),
                fault.checksum,
                fault.every,
                fault.duration_ms,
            )
        for check in setup.checks:
            self.checks.add(
                self.faults.lines[check.fault],
                _any_frame(check.can_id, check.is_extended),
                check.signal,
                check.goal,
                check.comparison,
                check.target,
                check.window_ms,
            )
        if setup.replay:
            is_there = setup.replay.path.is_file()
            if not is_there or not self.replay.load(setup.replay):
                missing.append(f"The log {setup.replay.path}")
        self._update_controls()
        if self._entries:
            self._table.selectRow(0)
        return missing

    def _remove(self) -> None:
        self._remove_rows({index.row() for index in self._table.selectedIndexes()})

    def _remove_rows(self, rows: set[int]) -> None:
        for row in sorted(rows, reverse=True):
            entry = self._entries.pop(row)
            entry.is_repeating = False
            self._apply(entry)
            with QSignalBlocker(self._table):
                self._table.removeRow(row)
        self._show_signals()
        self._update_controls()

    def _item_changed(self, item: QTableWidgetItem) -> None:
        entry = self._entries[item.row()]
        is_checked = item.checkState() == Qt.Checked
        try:
            if item.column() in (REPEAT, RANDOM):
                other = entry.is_random if item.column() == REPEAT else entry.is_repeating
                if is_checked and other and not self._allow_random():
                    is_checked = False
                if item.column() == REPEAT:
                    entry.is_repeating = is_checked
                else:
                    entry.is_random = is_checked
            elif item.column() == PERIOD:
                entry.period_ms = parse_integer(1, MAX_PERIOD_MS)(item.text())
            elif item.column() == DATA:
                data = parse_data(item.text(), entry.frame.is_fd)
                entry.frame = entry.frame._replace(data=data, length=len(data))
            self._show_error("")
        except ValueError as error:
            self._show_error(str(error))
        self._set_text(item.row(), PERIOD, str(entry.period_ms))
        self._apply(entry)
        self._update_controls()
        if item.column() in (DATA, RANDOM):
            self._show_signals()

    def _set_text(self, row: int, column: int, text: str) -> None:
        item = self._table.item(row, column)
        if item.text() != text:
            with QSignalBlocker(self._table):
                item.setText(text)
            # Blocking the signals also hides the change from the view.
            self._table.viewport().update()

    def _show_error(self, text: str) -> None:
        self._error.setText(text)
        self._error.setVisible(bool(text))

    def _add_from_database(self) -> None:
        if self._decoder.is_empty:
            self._show_error("The DBC file has no messages. Pick another one in “Decode with”.")
            return
        self._show_error("")
        dialog = MessageDialog(self, self._decoder.templates())
        if dialog.exec():
            for template in dialog.chosen():
                self.add(template.frame, template.cycle_ms)

    def _show_nodes(self) -> None:
        self._node_menu.clear()
        nodes = self._decoder.templates_by_node()
        if not nodes:
            self._show_error("The DBC file has no nodes. Pick another one in “Decode with”.")
            return
        for name, templates in nodes.items():
            noun = "message" if len(templates) == 1 else "messages"
            action = self._node_menu.addAction(f"{name or 'No sender'}  ({len(templates)} {noun})")
            action.setEnabled(bool(templates))
            action.triggered.connect(partial(self._add_all, templates))
        button = self._from_node
        self._node_menu.popup(button.mapToGlobal(button.rect().bottomLeft()))

    def _add_all(self, templates: list[MessageTemplate], *_) -> None:
        """Except those already in the list: the same ID twice would send conflicting values."""
        known = {frame_key(entry.frame) for entry in self._entries}
        new = [template for template in templates if frame_key(template.frame) not in known]
        self._show_error("" if new else "These messages are already in the list.")
        if not new:
            return
        first = len(self._entries)
        for template in new:
            self._append(template.frame, template.cycle_ms)
        self._update_controls()
        self._table.selectRow(first)

    def _add_raw(self) -> None:
        dialog = RawMessageDialog(self)
        if dialog.exec():
            self.add(dialog.frame)

    def _selected(self) -> int | None:
        rows = {index.row() for index in self._table.selectedIndexes()}
        return rows.pop() if len(rows) == 1 else None

    def _show_signals(self) -> None:
        row = self._selected()
        is_random = False
        inputs, title = [], "Select one message to change its signals."
        if row is not None:
            frame = self._entries[row].frame
            inputs = self._decoder.inputs(frame)
            name = self._decoder.message_name(frame)
            title = f"Signals of {name}" if name else "No signals: this ID isn't in the DBC file."
            is_random = self._entries[row].is_random
            if is_random:
                title += ": random within their range, each time it is sent"
        self._signals_title.setText(title)
        shown = (self._entries[row].key if inputs else None, [signal.name for signal in inputs])
        if shown == self._shown_inputs:
            # Changed in place, to keep the cursor in the field being used.
            for line, signal in enumerate(inputs):
                self._fill_signal(line, signal, is_random)
            return
        self._shown_inputs = shown
        self._signals.setRowCount(0)
        self._signals.setRowCount(len(inputs))
        for line, signal in enumerate(inputs):
            for column, text in enumerate((signal.name, "", signal.unit, signal.range)):
                item = QTableWidgetItem(text)
                item.setFlags(Qt.ItemIsEnabled)
                self._signals.setItem(line, column, item)
            if signal.names:
                editor = QComboBox(editable=True)
                editor.addItems(signal.names)
                editor.setInsertPolicy(QComboBox.NoInsert)
                editor.activated.connect(partial(self._signal_edited, signal.name, line))
                editor.lineEdit().editingFinished.connect(
                    partial(self._signal_edited, signal.name, line)
                )
            else:
                editor = QLineEdit()
                editor.editingFinished.connect(partial(self._signal_edited, signal.name, line))
            self._signals.setCellWidget(line, 1, editor)
            self._fill_signal(line, signal, is_random)

    def _fill_signal(self, line: int, signal: SignalInput, is_random: bool) -> None:
        editor = self._signals.cellWidget(line, 1)
        editor.setEnabled(not is_random)
        field = editor.lineEdit() if isinstance(editor, QComboBox) else editor
        field.setText(signal.text)
        # What is shown may be rounded: only a value that was typed is written to the frame.
        field.setProperty("shown", signal.text)
        text = f"{signal.range} (outside)" if signal.is_outside else signal.range
        self._signals.item(line, 3).setText(text)

    def _signal_edited(self, name: str, line: int, *_) -> None:
        editor = self._signals.cellWidget(line, 1)
        row = self._selected()
        if editor is None or row is None:
            return
        field = editor.lineEdit() if isinstance(editor, QComboBox) else editor
        if field.text() == field.property("shown"):
            return
        entry = self._entries[row]
        try:
            entry.frame = self._decoder.with_value(entry.frame, name, field.text())
            self._show_error("")
        except ValueError as error:
            self._show_error(str(error))
        self._set_text(row, DATA, format_data(entry.frame.data))
        self._apply(entry)
        self._show_signals()


def _any_frame(can_id: int, is_extended: bool) -> Frame:
    """To name a message by its ID."""
    return Frame(0.0, can_id, b"", 0, is_extended)


class MessageDialog(QDialog):
    def __init__(self, parent: QWidget, templates: list[MessageTemplate]) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add messages")
        self.resize(420, 480)
        self._templates = sorted(templates, key=lambda template: template.name.lower())
        find = QLineEdit(placeholderText="Find a message, by name or ID")
        find.textChanged.connect(self._filter)
        self._list = QListWidget()
        self._list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        for template in self._templates:
            self._list.addItem(QListWidgetItem(f"{template.name}  ({format_id(template.frame)})"))
        self._list.itemDoubleClicked.connect(self.accept)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(find)
        layout.addWidget(self._list, 1)
        layout.addWidget(buttons)

    def _filter(self, text: str) -> None:
        for row in range(self._list.count()):
            item = self._list.item(row)
            is_hidden = text.strip().lower() not in item.text().lower()
            item.setHidden(is_hidden)
            if is_hidden:
                item.setSelected(False)  # Or it would be added unseen.

    def chosen(self) -> list[MessageTemplate]:
        return [
            template
            for row, template in enumerate(self._templates)
            if self._list.item(row).isSelected()
        ]


class RawMessageDialog(QDialog):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add a raw message")
        self.setMinimumWidth(420)
        self.frame: Frame | None = None
        self._id = QLineEdit(placeholderText="In hex, such as 7DF")
        self._is_extended = QCheckBox("Extended (29-bit ID)")
        self._is_fd = QCheckBox("CAN FD")
        self._data = QLineEdit(placeholderText="In hex, such as 02 01 0C")
        self._error = QLabel()
        self._error.setWordWrap(True)
        set_kind(self._error, "error")
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._try_accept)
        buttons.rejected.connect(self.reject)
        form = QFormLayout()
        form.addRow("ID", self._id)
        form.addRow("", self._is_extended)
        form.addRow("", self._is_fd)
        form.addRow("Data", self._data)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self._error)
        layout.addWidget(buttons)

    def _try_accept(self) -> None:
        is_extended, is_fd = self._is_extended.isChecked(), self._is_fd.isChecked()
        try:
            can_id = parse_integer(0, MAX_CAN_ID, base=16)(self._id.text())
            if can_id > MAX_STANDARD_ID and not is_extended:
                raise ValueError("An ID above 7FF needs Extended.")
            data = parse_data(self._data.text(), is_fd)
        except ValueError as error:
            self._error.setText(str(error))
            return
        self.frame = Frame(0.0, can_id, data, len(data), is_extended, False, is_fd, is_fd)
        self.accept()
