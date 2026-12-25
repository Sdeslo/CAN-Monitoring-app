"""The Send tab's load test: random frames that keep the bus busy."""

import time
from functools import partial

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from can_monitor.buses.bus import BusSettings
from can_monitor.core.bus_load import frame_time_s
from can_monitor.core.random_traffic import RandomTraffic
from can_monitor.core.sender import LOAD_KEY, Sender
from can_monitor.database.fields import MAX_CAN_ID, MESSAGE_LENGTHS, parse_integer
from can_monitor.ui.theme import set_kind

MAX_STANDARD_ID = 0x7FF
MAX_CLASSIC_BYTES = 8
RATE_PERIOD_S = 1.0
FIELD_WIDTH_PX = 110


class LoadTest(QWidget):
    toggled = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.is_simulated = False
        """No real device can react, so starting needs no confirmation."""
        self.is_running = False
        self._sender: Sender | None = None
        self._settings: BusSettings | None = None
        self._rate_start = (0.0, 0)
        self._rate = 0.0

        self._load = QLineEdit("30")
        self._low_id, self._high_id = QLineEdit("500"), QLineEdit("5FF")
        self._id_kind = QComboBox()
        self._id_kind.addItems(["Standard IDs", "Extended IDs"])
        self._low_bytes, self._high_bytes = QLineEdit("0"), QLineEdit("8")
        self._frame_kind = QComboBox()
        self._frame_kind.addItems(["Classic CAN", "CAN FD"])
        self._fields = (
            self._load,
            self._low_id,
            self._high_id,
            self._id_kind,
            self._low_bytes,
            self._high_bytes,
            self._frame_kind,
        )
        self._low_id.setToolTip(
            "On CAN, low IDs go first. With IDs above those of the other messages, the load only "
            "takes the time they leave."
        )
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        for row, (text, *widgets) in enumerate(
            (
                ("Added load (%)", self._load),
                ("IDs (hex)", self._low_id, "to", self._high_id, self._id_kind),
                ("Data bytes", self._low_bytes, "to", self._high_bytes, self._frame_kind),
            )
        ):
            for column, widget in enumerate((text, *widgets)):
                if isinstance(widget, str):
                    widget = QLabel(widget)
                    set_kind(widget, "muted")
                elif isinstance(widget, QLineEdit):
                    widget.setFixedWidth(FIELD_WIDTH_PX)
                grid.addWidget(widget, row, column)
        grid.setColumnStretch(5, 1)

        self._start = QPushButton("Start load")
        set_kind(self._start, "primary")
        self._start.clicked.connect(self._toggle)
        self._status = QLabel()
        self._status.setWordWrap(True)
        set_kind(self._status, "muted")
        buttons = QHBoxLayout()
        buttons.addWidget(self._start)
        buttons.addWidget(self._status, 1)

        card = QFrame()
        set_kind(card, "card")
        inside = QVBoxLayout(card)
        inside.setContentsMargins(14, 12, 14, 12)
        inside.setSpacing(14)
        inside.addLayout(grid)
        inside.addLayout(buttons)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(card)
        layout.addStretch()
        self._update_controls()

    def set_connection(self, sender: Sender | None, settings: BusSettings | None) -> None:
        self._sender, self._settings = sender, settings
        self.show_stopped()

    def show_stopped(self) -> None:
        """The sender has already stopped."""
        self.is_running = False
        self._update_controls()

    def refresh(self, bus_load: str) -> None:
        if not self.is_running:
            return
        count = self._sender.counts[LOAD_KEY]
        start_s, start_count = self._rate_start
        elapsed_s = time.monotonic() - start_s
        if elapsed_s >= RATE_PERIOD_S:
            self._rate = (count - start_count) / elapsed_s
            self._rate_start = (time.monotonic(), count)
            self._set_status(
                f"{count:,} random frames sent, {self._rate:,.0f} per second. "
                f"Bus load with all traffic: {bus_load}."
            )

    def _toggle(self) -> None:
        if self.is_running:
            self._sender.stop_load()
            self.show_stopped()
            self.toggled.emit()
            return
        if self._sender is None:
            return
        try:
            load, traffic = self._read_fields()
        except ValueError as error:
            self._set_status(str(error), "error")
            return
        if not self.is_simulated and not self._confirm(load, traffic):
            return
        if self._sender is None:
            return  # The connection ended while the question was open.
        spacing = partial(self._spacing_s, self._settings, load)
        self._rate_start = (time.monotonic(), self._sender.counts[LOAD_KEY])
        self._sender.start_load(traffic.next_frame, spacing)
        self.is_running = True
        self._update_controls()
        self._set_status("Starting…")
        self.toggled.emit()

    @staticmethod
    def _spacing_s(settings: BusSettings, load: float, frame) -> float:
        return frame_time_s(frame, settings.bitrate, settings.data_bitrate) / load

    def _confirm(self, load: float, traffic: RandomTraffic) -> bool:
        width = 8 if traffic.is_extended else 3
        answer = QMessageBox.warning(
            self,
            "Start the load test?",
            f"Random frames with IDs {traffic.low_id:0{width}X} to {traffic.high_id:0{width}X} "
            f"will go out on the bus, for {load:.0%} of its time.\n\nDevices that know these IDs "
            "will act on random data. Only do this on a test bench, never on a vehicle or a "
            "machine in use.",
            QMessageBox.Ok | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        return answer == QMessageBox.Ok

    def _read_fields(self) -> tuple[float, RandomTraffic]:
        """Raises ValueError with a message for the user."""
        is_extended = self._id_kind.currentIndex() == 1
        is_fd = self._frame_kind.currentIndex() == 1
        max_id = MAX_CAN_ID if is_extended else MAX_STANDARD_ID
        max_bytes = MESSAGE_LENGTHS[-1] if is_fd else MAX_CLASSIC_BYTES
        load = _parse("Added load", self._load, 1, 100)
        low_id, high_id = (
            _parse("IDs", box, 0, max_id, base=16) for box in (self._low_id, self._high_id)
        )
        low, high = (
            _parse("Data bytes", box, 0, max_bytes) for box in (self._low_bytes, self._high_bytes)
        )
        if low_id > high_id:
            raise ValueError("IDs: the first one is above the last one.")
        lengths = tuple(length for length in MESSAGE_LENGTHS if low <= length <= high)
        if not lengths:
            raise ValueError(
                "Data bytes: the first number is above the last one, or CAN FD has no length "
                "between them."
            )
        return load / 100, RandomTraffic(low_id, high_id, lengths, is_extended, is_fd)

    def _update_controls(self) -> None:
        self._start.setText("Stop load" if self.is_running else "Start load")
        self._start.setEnabled(self._sender is not None)
        for widget in self._fields:
            widget.setEnabled(not self.is_running)
        if not self.is_running:
            self._set_status("Sends random IDs and data, to test how a bus copes.")

    def _set_status(self, text: str, kind: str = "muted") -> None:
        self._status.setText(text)
        set_kind(self._status, kind)


def _parse(label: str, box: QLineEdit, low: int, high: int, base: int = 10) -> int:
    try:
        return parse_integer(low, high, base)(box.text())
    except ValueError as error:
        raise ValueError(f"{label}: {error}") from None
