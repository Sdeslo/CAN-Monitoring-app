"""Runs slow work on its own thread, behind a dialog that shows the progress and can cancel."""

import threading
from collections.abc import Callable

from PySide6.QtCore import QEventLoop, Qt, QTimer
from PySide6.QtWidgets import QProgressDialog, QWidget

PROGRESS_STEPS = 1000
POLL_PERIOD_MS = 40


class Progress:
    def __init__(self, is_cancelled: Callable[[], bool]) -> None:
        self.is_cancelled = is_cancelled
        self.share = 0.0


def run_with_progress(
    parent: QWidget,
    title: str,
    text: str,
    work: Callable[[Progress], None],
    is_measured: bool = True,
) -> None:
    """Returns when the work is done, and raises what it raised. The rest of the app waits. Without
    is_measured, the dialog only shows that something goes on."""
    dialog = QProgressDialog(text, "Cancel", 0, PROGRESS_STEPS if is_measured else 0, parent)
    dialog.setWindowModality(Qt.ApplicationModal)
    dialog.setWindowTitle(title)
    dialog.setAutoClose(False)
    dialog.setAutoReset(False)
    progress = Progress(dialog.wasCanceled)
    errors: list[Exception] = []

    def run() -> None:
        try:
            work(progress)
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=run, name="slow-work")
    loop = QEventLoop()

    def poll() -> None:
        if is_measured:
            dialog.setValue(int(progress.share * PROGRESS_STEPS))
        if not thread.is_alive():
            loop.quit()

    timer = QTimer()
    timer.timeout.connect(poll)
    timer.start(POLL_PERIOD_MS)
    dialog.show()
    thread.start()
    loop.exec()
    timer.stop()
    dialog.close()
    dialog.deleteLater()
    if errors:
        raise errors[0]
