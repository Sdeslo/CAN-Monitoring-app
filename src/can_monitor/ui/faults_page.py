"""The Send tab's Faults page: frames dropped or broken on purpose."""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from can_monitor.core.faults import Fault
from can_monitor.core.frame import Frame
from can_monitor.core.send_setup import MAX_DURATION_MS, MAX_EVERY, SavedFault
from can_monitor.core.sender import Sender
from can_monitor.database.fields import parse_integer
from can_monitor.database.live import LiveDecoder, frame_key
from can_monitor.ui.tables import format_id, make_editor_table
from can_monitor.ui.theme import set_icon, set_kind

HEADERS = ("Message", "Fault", "Hits", "For", "Frames hit", "Checks", "")
MESSAGE, KIND, EVERY, DURATION, HITS, CHECKS, START = range(len(HEADERS))
WIDTHS = (230, 250, 120, 110, 90, 130)
DROP, CHECKSUM = "Drop frames", "Wrong checksum"
CHECKSUM_NAME = re.compile(r"crc|checksum|chksum|chks|cksum", re.IGNORECASE)
HINT = (
    "Faults only touch what this app sends, from the list above or a replay. They can't stop or "
    "change what other devices send."
)


@dataclass(eq=False)
class FaultLine:
    frame: Frame
    """Of the message, for its ID."""
    checksum: str | int | None
    """The name of a signal, or the place of a byte. None drops the frames."""
    every: int
    duration_ms: int | None
    fault: Fault | None = None
    """While it is on."""
    last_fault: Fault | None = None
    """The same, but it stays after the end."""

    @property
    def first_hit_s(self) -> float | None:
        """Unix time, of the latest run."""
        return self.last_fault.first_hit_s if self.last_fault else None


class FaultsPage(QWidget):
    active_changed = Signal(int)
    started = Signal(object)
    """With its FaultLine, like the next two."""
    stopped = Signal(object)
    removed = Signal(object)

    def __init__(self, messages: Callable[[], list[Frame]]) -> None:
        super().__init__()
        self.is_simulated = False
        """No real device can react, so starting needs no confirmation."""
        self._messages = messages
        self._decoder: LiveDecoder | None = None
        self._sender: Sender | None = None
        self._is_allowed = False
        """The user said yes to faults on this connection."""
        self.lines: list[FaultLine] = []

        add = QToolButton(text="Add fault…")
        add.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        set_icon(add, "add")
        add.clicked.connect(lambda: self._add())
        remove = QToolButton(text="Remove")
        remove.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        set_icon(remove, "clear")
        remove.setToolTip("Remove the selected faults")
        remove.clicked.connect(lambda: self._remove())
        self._status = QLabel()
        self._status.setWordWrap(True)
        self._show_status(HINT)
        bar = QHBoxLayout()
        bar.addWidget(add)
        bar.addWidget(remove)
        bar.addWidget(self._status, 1)
        self._table = make_editor_table(HEADERS, WIDTHS)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addLayout(bar)
        layout.addWidget(self._table, 1)

    @property
    def active_count(self) -> int:
        return sum(line.fault is not None for line in self.lines)

    @property
    def is_connected(self) -> bool:
        """In a mode that can send."""
        return self._sender is not None

    def label(self, line: FaultLine) -> str:
        row = self.lines.index(line)
        return f"{self._table.item(row, KIND).text()}, {self._name(line.frame)}"

    def show_checks(self, line: FaultLine, text: str, kind: str) -> None:
        if line in self.lines:
            label = self._table.cellWidget(self.lines.index(line), CHECKS)
            label.setText(text)
            set_kind(label, kind)

    def set_connection(self, sender: Sender | None) -> None:
        """The former connection has already ended."""
        self.show_stopped()
        self._sender, self._is_allowed = sender, False
        self._update_controls()

    def set_decoder(self, decoder: LiveDecoder) -> None:
        self._decoder = decoder
        for row, line in enumerate(self.lines):
            self._table.item(row, MESSAGE).setText(self._name(line.frame))

    def show_stopped(self) -> None:
        """The sender has already stopped."""
        for line in self.lines:
            if line.fault:
                self._note_hits(line)
                line.fault = None
                self.stopped.emit(line)
        self._update_controls()

    def refresh(self) -> None:
        """Also while the page is hidden, to notice the end of a fault."""
        if not self.active_count:
            return
        now_s = time.perf_counter()
        for line in self.lines:
            if line.fault:
                self._note_hits(line)
                if line.fault.is_over(now_s):
                    self._stop(line)

    def add(
        self,
        frame: Frame,
        checksum: str | int | None = None,
        every: int = 1,
        duration_ms: int | None = None,
    ) -> None:
        line = FaultLine(frame, checksum, every, duration_ms)
        self.lines.append(line)
        row = self._table.rowCount()
        self._table.insertRow(row)
        kind = DROP
        if checksum is not None:
            place = f"byte {checksum}" if isinstance(checksum, int) else checksum
            kind = f"{CHECKSUM} ({place})"
        texts = (
            self._name(frame),
            kind,
            "every frame" if every == 1 else f"1 frame in {every:,}",
            "until stopped" if duration_ms is None else f"{duration_ms:,} ms",
            "0",
        )
        for column, text in enumerate(texts):
            item = QTableWidgetItem(text)
            item.setFlags(item.flags() & ~Qt.ItemIsEditable)
            self._table.setItem(row, column, item)
        self._table.setCellWidget(row, CHECKS, QLabel())
        start = QToolButton()
        start.clicked.connect(partial(self.toggle, line))
        self._table.setCellWidget(row, START, start)
        self._table.selectRow(row)
        self._update_controls()

    def _name(self, frame: Frame) -> str:
        return message_label(self._decoder, frame)

    def _add(self) -> None:
        messages = {frame_key(f): f for f in self._messages() if not f.is_remote}
        if not messages:
            self._show_status("First add a message to the list above, or open a log.", "error")
            return
        self._show_status(HINT)
        dialog = FaultDialog(self, list(messages.values()), self._decoder)
        if dialog.exec():
            self.add(*dialog.chosen)

    def saved(self) -> list[SavedFault]:
        return [
            SavedFault(*frame_key(line.frame), line.checksum, line.every, line.duration_ms)
            for line in self.lines
        ]

    def clear(self) -> None:
        self._remove_rows(set(range(len(self.lines))))

    def _remove(self) -> None:
        self._remove_rows({index.row() for index in self._table.selectedIndexes()})

    def _remove_rows(self, rows: set[int]) -> None:
        for row in sorted(rows, reverse=True):
            line = self.lines[row]
            self._stop(line)
            del self.lines[row]
            self._table.removeRow(row)
            self.removed.emit(line)

    def toggle(self, line: FaultLine, *_) -> None:
        if line.fault:
            self._stop(line)
            return
        if not self._allow():
            return
        bits = None
        if isinstance(line.checksum, int):
            bits = bytes(line.checksum) + b"\xff"
        elif line.checksum:
            bits = self._decoder.signal_bits(line.frame, line.checksum)
            if bits is None:
                name = message_label(self._decoder, line.frame)
                self._show_status(f"The DBC file has no {line.checksum} in {name}.", "error")
                return
        self._show_status(HINT)
        duration_s = None if line.duration_ms is None else line.duration_ms / 1000
        line.fault = Fault(line.frame.can_id, line.frame.is_extended, bits, line.every, duration_s)
        line.last_fault = line.fault
        self.started.emit(line)
        self._sender.start_fault(line.fault)
        self._update_controls()

    def _allow(self) -> bool:
        """Asks once per connection. False too when the connection ended meanwhile."""
        sender = self._sender
        if sender and not self._is_allowed and not self.is_simulated:
            answer = QMessageBox.warning(
                self,
                "Send faults?",
                "Devices will miss messages, or get broken ones, and may stop or go into a "
                "fault mode. Only do this on a test bench, never on a vehicle or a machine in use.",
                QMessageBox.Ok | QMessageBox.Cancel,
                QMessageBox.Cancel,
            )
            if answer != QMessageBox.Ok or self._sender is not sender:
                return False
            self._is_allowed = True
        return sender is not None

    def _stop(self, line: FaultLine) -> None:
        if line.fault and self._sender:
            self._sender.stop_fault(line.fault)
            self._note_hits(line)
            line.fault = None
            self.stopped.emit(line)
        self._update_controls()

    def _note_hits(self, line: FaultLine) -> None:
        row = self.lines.index(line)
        self._table.item(row, HITS).setText(f"{line.fault.hit_count:,}")

    def _update_controls(self) -> None:
        for row, line in enumerate(self.lines):
            button = self._table.cellWidget(row, START)
            button.setText("Stop" if line.fault else "Start")
            button.setEnabled(self._sender is not None)
        self.active_changed.emit(self.active_count)

    def _show_status(self, text: str, kind: str = "muted") -> None:
        self._status.setText(text)
        set_kind(self._status, kind)


def message_label(decoder: LiveDecoder, frame: Frame) -> str:
    name = decoder.message_name(frame)
    return f"{name}  ({format_id(frame)})" if name else format_id(frame)


class FaultDialog(QDialog):
    def __init__(self, parent: QWidget, messages: list[Frame], decoder: LiveDecoder) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add a fault")
        self.setMinimumWidth(460)
        self._messages, self._decoder = messages, decoder
        self.chosen: tuple[Frame, str | int | None, int, int | None] | None = None
        self._message = QComboBox()
        self._message.addItems([message_label(decoder, frame) for frame in messages])
        self._message.currentIndexChanged.connect(self._fill_checksums)
        self._kind = QComboBox()
        self._kind.addItems([DROP, CHECKSUM])
        self._kind.currentIndexChanged.connect(self._show_checksum)
        self._checksum = QComboBox()
        self._checksum.setToolTip(
            "Where the message keeps its checksum. All its bits are inverted."
        )
        self._every = QLineEdit("1")
        self._every.setToolTip("1 hits every frame, 10 hits the first one and then one in ten")
        self._duration = QLineEdit(placeholderText="Until stopped")
        self._error = QLabel()
        self._error.setWordWrap(True)
        set_kind(self._error, "error")
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._try_accept)
        buttons.rejected.connect(self.reject)
        self._form = QFormLayout()
        self._form.addRow("Message", self._message)
        self._form.addRow("Fault", self._kind)
        self._form.addRow("Checksum in", self._checksum)
        self._form.addRow("One frame in", self._every)
        self._form.addRow("For (ms)", self._duration)
        layout = QVBoxLayout(self)
        layout.addLayout(self._form)
        layout.addWidget(self._error)
        layout.addWidget(buttons)
        self._fill_checksums()
        self._show_checksum()

    def _fill_checksums(self) -> None:
        frame = self._messages[self._message.currentIndex()]
        names = self._decoder.signal_names(frame)
        self._checksum.clear()
        self._checksum.addItem("Choose a signal or a byte")
        for name in names:
            self._checksum.addItem(name, name)
        for byte in range(len(frame.data)):
            self._checksum.addItem(f"Byte {byte}", byte)
        likely = [i for i, name in enumerate(names, 1) if CHECKSUM_NAME.search(name)]
        self._checksum.setCurrentIndex(likely[0] if likely else 0)

    def _show_checksum(self) -> None:
        self._form.setRowVisible(self._checksum, self._kind.currentText() == CHECKSUM)

    def _try_accept(self) -> None:
        checksum = None
        try:
            if self._kind.currentText() == CHECKSUM:
                checksum = self._checksum.currentData()
                if checksum is None:
                    raise ValueError("Checksum in: choose where the message keeps its checksum.")
            every = _parse("One frame in", self._every, MAX_EVERY)
            has_end = bool(self._duration.text().strip())
            duration_ms = _parse("For", self._duration, MAX_DURATION_MS) if has_end else None
        except ValueError as error:
            self._error.setText(str(error))
            return
        self.chosen = self._messages[self._message.currentIndex()], checksum, every, duration_ms
        self.accept()


def _parse(label: str, box: QLineEdit, high: int) -> int:
    try:
        return parse_integer(1, high)(box.text())
    except ValueError as error:
        raise ValueError(f"{label}: {error}") from None
