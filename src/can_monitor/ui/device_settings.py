import logging
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from can_monitor.buses.bus import BusError
from can_monitor.buses.firmware_update import (
    PROGRAMMER_PAGE,
    Firmware,
    UpdateError,
    find_boards,
    find_programmer,
    read_firmware,
    update_firmware,
)
from can_monitor.buses.slcan import SlcanBus, set_termination
from can_monitor.core.session import Session, SessionState
from can_monitor.ui.theme import set_kind

logger = logging.getLogger(__name__)
CARD_MAX_WIDTH_PX = 760
TERMINATION_HINT = (
    "The adapter's own 120 Ω resistor between CAN_H and CAN_L. A CAN bus needs one at each of its "
    "two ends, and no more: switch it on only if the adapter is at an end that has none."
)
FIRMWARE_HINT = (
    "Writes a new firmware file (.elf or .bin) to the adapter over USB, with ST's "
    "STM32CubeProgrammer. If an update fails, the adapter can be updated again."
)
OTHER_ADAPTER = "Only the CAN-USB-adapter has these settings. Choose it in the Monitor tab."


class _Job:
    """Work that waits for the adapter, on its own thread so that the window doesn't freeze."""

    def __init__(self, work: Callable[["_Job"], object], then: Callable[["_Job"], None]) -> None:
        self.status = ""
        self.error = ""
        self.result: object = None
        self.then = then
        self.is_done = False
        threading.Thread(target=self._run, args=(work,), name="adapter-job", daemon=True).start()

    def report(self, status: str) -> None:
        self.status = status

    def _run(self, work: Callable[["_Job"], object]) -> None:
        try:
            self.result = work(self)
        except (BusError, UpdateError) as error:
            self.error = str(error)
        except Exception:
            logger.exception("Talking to the adapter stopped on an unexpected error.")
            self.error = "Unexpected error. The details are in the console."
        self.is_done = True


class DeviceSettings(QWidget):
    busy_changed = Signal()
    """While busy, the adapter's port is taken: the Monitor must not connect or disconnect."""
    adapters_changed = Signal()
    """The adapter restarted, maybe on another port."""

    def __init__(self) -> None:
        super().__init__()
        self.is_flashing = False
        self._is_port_taken = False
        self._job: _Job | None = None
        self._port_name: str | None = None
        self._session: Session | None = None
        self._state: SessionState | None = None
        self._firmware: Firmware | None = None
        self._programmer: Path | None = None

        self._adapter = QLabel()
        set_kind(self._adapter, "heading")
        self._adapter_hint = QLabel(OTHER_ADAPTER)
        set_kind(self._adapter_hint, "muted")

        self._on, self._off = QPushButton("Switch on"), QPushButton("Switch off")
        self._on.clicked.connect(partial(self._switch_termination, True))
        self._off.clicked.connect(partial(self._switch_termination, False))
        self._termination_status = _status_label()

        self._choose = QPushButton("Choose file…")
        self._choose.clicked.connect(self._choose_file)
        self._file = _status_label()
        self._flash = QPushButton("Update firmware…")
        set_kind(self._flash, "primary")
        self._flash.clicked.connect(self._look_for_boards)
        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setTextVisible(False)
        self._progress.setFixedHeight(6)
        self._firmware_status = _status_label()
        self._firmware_status.setOpenExternalLinks(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 16)
        layout.setSpacing(12)
        layout.addWidget(self._adapter)
        layout.addWidget(self._adapter_hint)
        layout.addWidget(
            _card("Termination", TERMINATION_HINT, (self._on, self._off), self._termination_status)
        )
        layout.addWidget(
            _card(
                "Firmware",
                FIRMWARE_HINT,
                (self._choose, self._file),
                (self._flash,),
                self._progress,
                self._firmware_status,
            )
        )
        layout.addStretch()
        self._show_file()
        self.set_adapter(None, "")

    @property
    def is_busy(self) -> bool:
        return self._job is not None

    def set_adapter(self, port_name: str | None, label: str) -> None:
        """The one chosen in the Monitor. Without a port name, it is not our own adapter."""
        if port_name != self._port_name:
            self._forget_termination()
        self._port_name = port_name
        self._adapter.setText(label)
        self._update_controls()

    def set_port_taken(self, is_taken: bool) -> None:
        """While the Monitor autodetects, the adapter's port is its own."""
        self._is_port_taken = is_taken
        self._update_controls()

    def refresh(self, session: Session | None) -> None:
        self._session = session
        state = session.state if session else None
        if state is not self._state:
            self._state = state
            if state is SessionState.FAILED:
                self._forget_termination()  # It may have been unplugged.
            self._update_controls()
        job = self._job
        if job is None:
            return
        if self.is_flashing and job.status:
            _show(self._firmware_status, job.status)
        if job.is_done:
            self._job = None
            job.then(job)
            self._update_controls()
            self.busy_changed.emit()

    def _start(self, work: Callable[[_Job], object], then: Callable[[_Job], None]) -> None:
        self._job = _Job(work, then)
        self._update_controls()
        self.busy_changed.emit()

    def _update_controls(self) -> None:
        is_ours = self._port_name is not None
        is_connected = self._state in (SessionState.CONNECTING, SessionState.CONNECTED)
        is_free = (
            not self.is_busy
            and not self._is_port_taken
            and self._state is not SessionState.CONNECTING
        )
        self._adapter_hint.setVisible(not is_ours)
        for button in (self._on, self._off):
            button.setEnabled(is_ours and is_free)
        self._choose.setEnabled(not self.is_busy)
        # Without our adapter too: a board in update mode has no port to choose.
        self._flash.setEnabled(
            self._firmware is not None
            and not self.is_busy
            and not self._is_port_taken
            and not is_connected
        )
        self._flash.setToolTip("Disconnect in the Monitor tab first." if is_connected else "")
        self._progress.setVisible(self.is_flashing)

    def _forget_termination(self) -> None:
        # The adapter has no command to read it back.
        _show(
            self._termination_status,
            "Off each time it is plugged in. The adapter can't report its current state.",
        )

    def _switch_termination(self, is_enabled: bool) -> None:
        bus = self._session.bus if self._session else None
        if isinstance(bus, SlcanBus):
            work = partial(bus.set_termination, is_enabled)
        else:
            work = partial(set_termination, self._port_name, is_enabled)
        _show(self._termination_status, "Switching…")
        self._start(lambda job: work(), partial(self._show_termination, is_enabled))

    def _show_termination(self, is_enabled: bool, job: _Job) -> None:
        if job.error:
            _show(self._termination_status, job.error, "error")
            return
        now = time.strftime("%H:%M:%S")
        text = f"Switched {'on' if is_enabled else 'off'} at {now}."
        if is_enabled:
            text += " It stays on until you switch it off or unplug the adapter."
        _show(self._termination_status, text, "success")

    def _choose_file(self) -> None:
        name, _ = QFileDialog.getOpenFileName(
            self, "Choose the adapter's firmware", "", "Firmware (*.elf *.bin)"
        )
        if name:
            self.open_firmware(Path(name))

    def open_firmware(self, path: Path) -> None:
        try:
            self._firmware = read_firmware(path)
            _show(self._firmware_status, "")
        except UpdateError as error:
            self._firmware = None
            _show(self._firmware_status, str(error), "error")
        self._show_file()
        self._update_controls()

    def _show_file(self) -> None:
        if self._firmware is None:
            _show(self._file, "No file chosen.")
            return
        built = time.strftime("%Y-%m-%d %H:%M", time.localtime(self._firmware.modified_s))
        _show(self._file, f"{self._firmware.path.name}, saved {built}", "")
        self._file.setToolTip(str(self._firmware.path))

    def _look_for_boards(self) -> None:
        self._programmer = find_programmer()
        if self._programmer is None:
            _show(
                self._firmware_status,
                f'This needs <a href="{PROGRAMMER_PAGE}">STM32CubeProgrammer</a>, a free tool from '
                "ST. Install it, then try again.",
                "error",
            )
            return
        _show(self._firmware_status, "Looking for the adapter…")
        programmer = self._programmer
        self._start(lambda job: find_boards(programmer), self._confirm_update)

    def _confirm_update(self, job: _Job) -> None:
        """Says exactly which board is written before anything changes."""
        boards = job.result
        if job.error or len(boards) > 1:
            text = job.error or "Several boards are in update mode. Unplug the others."
            _show(self._firmware_status, text, "error")
            return
        if not boards and self._port_name is None:
            _show(
                self._firmware_status,
                "No adapter found. Choose it in the Monitor tab or, if its firmware no longer "
                "starts, hold its BOOT0 button while plugging it in.",
                "error",
            )
            return
        port_name = None if boards else self._port_name
        target = (
            f"the adapter on {port_name}"
            if port_name
            else "the board that is already in update mode"
        )
        answer = QMessageBox.warning(
            self,
            "Update the firmware?",
            f"{self._firmware.path.name} will replace the firmware of {target}.\n\n"
            "The app checked that the file fits the adapter's chip, not that it is the adapter's "
            "own firmware. The termination goes off during the update. Don't unplug the adapter "
            "until it is finished.",
            QMessageBox.Ok | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if answer != QMessageBox.Ok:
            _show(self._firmware_status, "Nothing was changed.")
            return
        programmer, firmware = self._programmer, self._firmware
        self.is_flashing = True
        self._start(
            lambda job: update_firmware(programmer, firmware, port_name, job.report),
            self._show_update,
        )

    def _show_update(self, job: _Job) -> None:
        self.is_flashing = False
        self._forget_termination()
        if job.error:
            _show(self._firmware_status, job.error, "error")
        elif job.result:
            _show(self._firmware_status, "Updated and checked. The adapter is ready.", "success")
        else:
            _show(
                self._firmware_status,
                "Updated and checked, but the adapter did not restart by itself. Unplug it, plug "
                "it back in, then click Rescan in the Monitor tab.",
                "success",
            )
        self.adapters_changed.emit()


def _status_label() -> QLabel:
    label = QLabel()
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextBrowserInteraction)
    return label


def _show(label: QLabel, text: str, kind: str = "muted") -> None:
    if label.text() != text:
        label.setText(text)
    set_kind(label, kind)


def _card(title: str, hint: str, *rows: QWidget | tuple[QWidget, ...]) -> QFrame:
    card = QFrame()
    card.setMaximumWidth(CARD_MAX_WIDTH_PX)
    set_kind(card, "card")
    layout = QVBoxLayout(card)
    layout.setContentsMargins(14, 12, 14, 12)
    layout.setSpacing(10)
    title_label, hint_label = QLabel(title), QLabel(hint)
    set_kind(title_label, "heading")
    set_kind(hint_label, "muted")
    hint_label.setWordWrap(True)
    layout.addWidget(title_label)
    layout.addWidget(hint_label)
    for row in rows:
        if isinstance(row, QWidget):
            layout.addWidget(row)
            continue
        line = QHBoxLayout()
        for widget in row:
            line.addWidget(widget, 1 if isinstance(widget, QLabel) else 0)
        if not isinstance(row[-1], QLabel):
            line.addStretch()
        layout.addLayout(line)
    return card
