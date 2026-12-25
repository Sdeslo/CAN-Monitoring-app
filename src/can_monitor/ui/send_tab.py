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
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from can_monitor.core.frame import Frame
from can_monitor.core.sender import Sender
from can_monitor.core.session import Session, SessionState
from can_monitor.database.document import Document
from can_monitor.database.fields import MAX_CAN_ID, MESSAGE_LENGTHS, parse_integer
from can_monitor.database.live import DEFAULT_CYCLE_MS, LiveDecoder, MessageTemplate, SignalInput
from can_monitor.ui.database_choice import DatabaseChoice
from can_monitor.ui.load_test import MAX_CLASSIC_BYTES, MAX_STANDARD_ID, LoadTest
from can_monitor.ui.tables import ROW_PADDING_PX, format_id, format_kind
from can_monitor.ui.theme import fixed_font, set_icon, set_kind

MAX_PERIOD_MS = 3_600_000
HEADERS = ("ID", "Message", "Type", "Data", "Repeat", "Every (ms)", "Sent", "")
ID, MESSAGE, TYPE, DATA, REPEAT, PERIOD, SENT, SEND = range(len(HEADERS))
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


class SendTab(QWidget):
    """Nothing is sent without a click: connecting sends nothing, and disconnecting ends every
    repeat, so that none starts again by itself."""

    repeating_changed = Signal(int)

    def __init__(self, editor_document: Callable[[], Document]) -> None:
        super().__init__()
        self._entries: list[_Entry] = []
        self._keys = count()
        self._sender: Sender | None = None
        self._decoder: LiveDecoder | None = None
        self._shown_inputs: tuple | None = None

        from_database = self._button("From database…", "add", self._add_from_database)
        from_database.setToolTip("Add a message of the DBC file, with its signals")
        raw = self._button("Raw message…", "add", self._add_raw)
        raw.setToolTip("Add a message from its ID and its bytes")
        remove = self._button("Remove", "clear", self._remove)
        remove.setToolTip("Remove the selected messages")
        self._stop_all = self._button("Stop all", "stop", self.stop_all)
        self._stop_all.setToolTip("Stop every repeating message and the load test")
        self.database_choice = DatabaseChoice(editor_document)
        self.database_choice.failed.connect(
            lambda error: QMessageBox.warning(self, "Decode with", error)
        )
        label = QLabel("Decode with")
        set_kind(label, "muted")
        bar = QHBoxLayout()
        for widget in (from_database, raw, remove):
            bar.addWidget(widget)
        bar.addStretch()
        for widget in (label, self.database_choice, self._stop_all):
            bar.addWidget(widget)

        self._state = QLabel(NOT_CONNECTED)
        self._state.setWordWrap(True)
        set_kind(self._state, "muted")
        self._error = QLabel()
        self._error.setWordWrap(True)
        set_kind(self._error, "error")

        self._table = _make_table(HEADERS, (100, 190, 90, 300, 65, 90, 80))
        self._table.itemChanged.connect(self._item_changed)
        self._table.itemSelectionChanged.connect(self._show_signals)
        self._signals_title = QLabel()
        set_kind(self._signals_title, "heading")
        self._signals = _make_table(SIGNAL_HEADERS, (260, 200, 100))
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
        pages = QStackedWidget()
        self._page_buttons = QButtonGroup(self)
        page_bar = QHBoxLayout()
        for i, (text, page) in enumerate((("Signals", signals), ("Load test", self.load_test))):
            button = QToolButton(text=text, checkable=True)
            self._page_buttons.addButton(button, i)
            pages.addWidget(page)
            page_bar.addWidget(button)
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
        layout.addWidget(self._state)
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

    # Following the connection and the database

    def refresh(self, session: Session | None, bus_load: str) -> None:
        """Called regularly by the window."""
        is_connected = session is not None and session.state is SessionState.CONNECTED
        sender = session.sender if is_connected else None
        if sender is not self._sender:
            self._end_repeats()
            self._sender = sender
            self.load_test.set_connection(sender, session.settings if sender else None)
            self._update_controls()
        if not self.isVisible():
            return
        state, kind = NOT_CONNECTED, "muted"
        if is_connected:
            state = session.send_problem or ("Ready to send." if sender else LISTEN_ONLY)
            kind = "success" if state == "Ready to send." else "error"
        if state != self._state.text():
            self._state.setText(state)
            set_kind(self._state, kind)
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
        for row, entry in enumerate(self._entries):
            self._set_text(row, MESSAGE, self._decoder.message_name(entry.frame))
        self._shown_inputs = None
        self._show_signals()

    def _update_controls(self) -> None:
        can_send = self._sender is not None
        repeating = sum(entry.is_repeating for entry in self._entries)
        repeating += self.load_test.is_running
        self._stop_all.setEnabled(repeating > 0)
        with QSignalBlocker(self._table):
            for row, entry in enumerate(self._entries):
                self._table.cellWidget(row, SEND).setEnabled(can_send)
                item = self._table.item(row, REPEAT)
                flags = item.flags() | Qt.ItemIsEnabled | Qt.ItemIsUserCheckable
                item.setFlags(flags if can_send else flags & ~Qt.ItemIsEnabled)
                item.setCheckState(Qt.Checked if entry.is_repeating else Qt.Unchecked)
        self.repeating_changed.emit(repeating)

    # Sending

    def _send_once(self, entry: _Entry) -> None:
        if self._sender:
            self._sender.send_once(entry.key, entry.frame)

    def _apply(self, entry: _Entry) -> None:
        """Hands a change to the sender."""
        if self._sender is None:
            entry.is_repeating = False
        elif entry.is_repeating:
            self._sender.repeat(entry.key, entry.frame, entry.period_ms / 1000)
        else:
            self._sender.stop(entry.key)

    def stop_all(self) -> None:
        if self._sender:
            self._sender.stop_all()
        self.load_test.show_stopped()
        self._end_repeats()
        self._update_controls()

    def _end_repeats(self) -> None:
        for entry in self._entries:
            entry.is_repeating = False

    # The list

    def add(self, frame: Frame, period_ms: int = DEFAULT_CYCLE_MS) -> None:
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
            self._table.item(row, PERIOD).setToolTip("Double-click to change")
            send = QToolButton(text="Send")
            send.setToolTip("Send once")
            # On click too, so that a value still being typed is taken first.
            send.setFocusPolicy(Qt.StrongFocus)
            send.clicked.connect(partial(self._send_once, entry))
            self._table.setCellWidget(row, SEND, send)
        self._update_controls()
        self._table.selectRow(row)

    def _remove(self) -> None:
        for row in sorted({i.row() for i in self._table.selectedIndexes()}, reverse=True):
            entry = self._entries.pop(row)
            entry.is_repeating = False
            self._apply(entry)
            with QSignalBlocker(self._table):
                self._table.removeRow(row)
        self._show_signals()
        self._update_controls()

    def _item_changed(self, item: QTableWidgetItem) -> None:
        entry = self._entries[item.row()]
        try:
            if item.column() == REPEAT:
                entry.is_repeating = item.checkState() == Qt.Checked
            elif item.column() == PERIOD:
                entry.period_ms = parse_integer(1, MAX_PERIOD_MS)(item.text())
            elif item.column() == DATA:
                data = parse_data(item.text(), entry.frame.is_fd)
                entry.frame = entry.frame._replace(data=data, length=len(data))
            self._show_error("")
        except ValueError as error:
            self._show_error(str(error))
        self._set_text(item.row(), PERIOD, str(entry.period_ms))
        self._set_text(item.row(), DATA, format_data(entry.frame.data))
        self._apply(entry)
        self._update_controls()
        if item.column() == DATA:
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

    def _add_raw(self) -> None:
        dialog = RawMessageDialog(self)
        if dialog.exec():
            self.add(dialog.frame)

    # The signals of the selected message

    def _selected(self) -> int | None:
        rows = {index.row() for index in self._table.selectedIndexes()}
        return rows.pop() if len(rows) == 1 else None

    def _show_signals(self) -> None:
        row = self._selected()
        inputs, title = [], "Select one message to change its signals."
        if row is not None:
            frame = self._entries[row].frame
            inputs = self._decoder.inputs(frame)
            name = self._decoder.message_name(frame)
            title = f"Signals of {name}" if name else "No signals: this ID isn't in the DBC file."
        self._signals_title.setText(title)
        shown = (self._entries[row].key if inputs else None, [signal.name for signal in inputs])
        if shown == self._shown_inputs:
            # Changed in place, to keep the cursor in the field being used.
            for line, signal in enumerate(inputs):
                self._fill_signal(line, signal)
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
            self._fill_signal(line, signal)

    def _fill_signal(self, line: int, signal: SignalInput) -> None:
        editor = self._signals.cellWidget(line, 1)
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


def _make_table(headers: tuple[str, ...], widths: tuple[int, ...]) -> QTableWidget:
    table = QTableWidget(0, len(headers))
    set_kind(table, "editor")
    table.setHorizontalHeaderLabels(headers)
    table.setShowGrid(False)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(2 * ROW_PADDING_PX + table.fontMetrics().height())
    header: QHeaderView = table.horizontalHeader()
    header.setStretchLastSection(True)
    header.setHighlightSections(False)
    header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    for column, width in enumerate(widths):
        table.setColumnWidth(column, width)
    return table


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
