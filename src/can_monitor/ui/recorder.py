"""The Monitor's Record button: records every frame, then saves them in the format chosen."""

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QEventLoop, QStandardPaths, Qt, QTimer
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressDialog,
    QToolButton,
    QWidget,
)

from can_monitor.core.recording import Recording
from can_monitor.core.traffic import Traffic
from can_monitor.database.document import Document
from can_monitor.database.live import LiveDecoder
from can_monitor.logs.export import (
    FORMATS,
    Export,
    ExportCancelled,
    ExportError,
    LogFormat,
    save,
)
from can_monitor.ui.theme import set_icon, set_kind

logger = logging.getLogger(__name__)
RECORD_HINT = (
    "Record every frame from now on, also those the filter hides or that come while paused "
    "(Ctrl+R).\nThe format is chosen when saving."
)
PROGRESS_STEPS = 1000
POLL_PERIOD_MS = 40


class Recorder(QWidget):
    """Shows the recording and saves it. The button itself is `action`."""

    def __init__(self, traffic: Traffic, document: Callable[[], Document]) -> None:
        super().__init__()
        self._traffic = traffic
        self._document = document
        self._recording: Recording | None = None
        self._is_saved = True
        self._folder = Path(
            QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        )
        self._name = ""

        self.action = QAction("Record", self, shortcut=QKeySequence("Ctrl+R"))
        self.action.triggered.connect(self._toggle)
        self._status = QLabel()
        self._save = QToolButton(text="Save recording…")
        self._save.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self._save.setToolTip("Save it, or save it again in another format")
        set_icon(self._save, "save")
        self._save.clicked.connect(self.save)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._status)
        layout.addWidget(self._save)
        # So that the page below doesn't move when the button appears.
        self.setMinimumHeight(self._save.sizeHint().height())
        self._update_controls(is_connected=False)

    @property
    def is_running(self) -> bool:
        return self._recording is not None and self._recording.is_running

    def refresh(self, is_connected: bool) -> None:
        recording = self._recording
        if recording and recording.is_running:
            if is_connected:
                self._show(f"● Recording {_describe(recording)}", "error")
            else:
                recording.stop()
        # It can also stop by itself, when the disk is full.
        if recording and not recording.is_running and self._traffic.recording:
            self._traffic.recording = None
            if recording.frame_count == 0:
                self._forget()
                self._show(recording.problem or "Nothing was recorded.", "muted")
            else:
                text = f"{recording.problem} Not saved yet: {_describe(recording)}".strip()
                self._show(text, "error" if recording.problem else "muted")
        self._update_controls(is_connected)

    def confirm_discard(self) -> bool:
        """True if there is nothing to lose, or once the user has saved or given it up."""
        if self._recording is None or (self._is_saved and not self.is_running):
            return True
        answer = QMessageBox.question(
            self,
            "Save the recording?",
            f"The recording of {_describe(self._recording)} is not saved.",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Save,
        )
        if answer == QMessageBox.Discard:
            return True
        if answer != QMessageBox.Save:
            return False
        self._stop()
        return self._recording is None or self.save()

    def close_recording(self) -> None:
        self._traffic.recording = None
        self._forget()

    def save(self) -> bool:
        document = self._document()
        decoder = LiveDecoder(document)
        labels = {
            f"{f.label}{f' with {_database_name(document)}' if f.is_decoded else ''} "
            f"(*{f.suffix})": f
            for f in FORMATS
            if not (f.is_decoded and decoder.is_empty)
        }
        chosen, label = QFileDialog.getSaveFileName(
            self, "Save the recording", str(self._folder / self._name), ";;".join(labels)
        )
        if not chosen:
            return False
        log_format = labels.get(label, FORMATS[0])
        path = Path(chosen)
        if path.suffix.lower() != log_format.suffix:
            path = path.with_name(path.name + log_format.suffix)
            # The dialog only asked about the name without its ending.
            if path.exists() and not self._confirm_replace(path):
                return False
        self._folder, self._name = path.parent, path.stem
        return self._write(log_format, path, document, decoder)

    def _write(
        self, log_format: LogFormat, path: Path, document: Document, decoder: LiveDecoder
    ) -> bool:
        progress = QProgressDialog(f"Saving {path.name}…", "Cancel", 0, PROGRESS_STEPS, self)
        # The database must not change meanwhile, so the rest of the window waits from the start.
        progress.setWindowModality(Qt.ApplicationModal)
        progress.setWindowTitle("Save the recording")
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        done = [0.0]
        export = Export(
            self._recording,
            path,
            document.database,
            decoder,
            progress=lambda share: done.__setitem__(0, share),
            is_cancelled=progress.wasCanceled,
        )
        errors: list[str] = []

        def work() -> None:
            try:
                save(log_format, export)
            except ExportCancelled:
                errors.append("")
            except ExportError as error:
                errors.append(str(error))
            except Exception:
                logger.exception("Saving the recording to %s failed.", path)
                errors.append("Unexpected error. The details are in the console.")

        thread = threading.Thread(target=work, name="save-recording")
        loop = QEventLoop()

        def poll() -> None:
            progress.setValue(int(done[0] * PROGRESS_STEPS))
            if not thread.is_alive():
                loop.quit()

        timer = QTimer()
        timer.timeout.connect(poll)
        timer.start(POLL_PERIOD_MS)
        progress.show()
        thread.start()
        loop.exec()
        timer.stop()
        progress.close()
        progress.deleteLater()

        if errors:
            if errors[0]:
                QMessageBox.warning(self, "Save the recording", errors[0])
            return False
        self._is_saved = True
        text = f"Saved: {path.name}"
        if export.left_out_count:
            text += f" ({export.left_out_count:,} frames left out: not in the DBC file)"
        self._show(text, "success")
        self._status.setToolTip(str(path))
        return True

    def _confirm_replace(self, path: Path) -> bool:
        answer = QMessageBox.question(self, "Replace the file?", f"{path.name} already exists.")
        return answer == QMessageBox.Yes

    def _toggle(self) -> None:
        if self.is_running:
            self._stop()
            if self._recording:
                self.save()
            return
        if not self.confirm_discard():
            return
        self._forget()
        try:
            self._recording = Recording()
        except OSError as error:
            self._show(f"Recording can't start: {error.strerror or error}.", "error")
            return
        self._is_saved = False
        self._name = time.strftime("CAN %Y-%m-%d %H-%M-%S")
        self._status.setToolTip("")
        self._traffic.recording = self._recording
        self.refresh(is_connected=True)

    def _stop(self) -> None:
        self._recording.stop()
        self.refresh(is_connected=True)

    def _forget(self) -> None:
        if self._recording:
            self._recording.close()
        self._recording = None
        self._is_saved = True

    def _show(self, text: str, kind: str) -> None:
        self._status.setText(text)
        set_kind(self._status, kind)

    def _update_controls(self, is_connected: bool) -> None:
        is_running = self.is_running
        if self.action.text() != ("Stop" if is_running else "Record") or not self.action.toolTip():
            self.action.setText("Stop" if is_running else "Record")
            set_icon(self.action, "stop" if is_running else "record")
        self.action.setEnabled(is_connected)
        self.action.setToolTip(
            "Stop recording and save (Ctrl+R)"
            if is_running
            else RECORD_HINT
            if is_connected
            else "Connect first, then record."
        )
        self._save.setVisible(self._recording is not None and not is_running)


def _database_name(document: Document) -> str:
    return document.path.name if document.path else "the database editor"


def _describe(recording: Recording) -> str:
    minutes, seconds = divmod(int(recording.duration_s), 60)
    return f"{minutes:02}:{seconds:02}, {recording.frame_count:,} frames"
