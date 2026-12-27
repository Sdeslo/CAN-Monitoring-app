import logging
import threading

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QPushButton

from can_monitor.buses.bus import BusError
from can_monitor.buses.slcan import DetectedBitrates, NothingHeard, detect_bitrates

logger = logging.getLogger(__name__)
HINT = (
    "Finds the bus's bitrates by listening, without ever driving the bus. The bus needs traffic, "
    "ideally from two devices or more."
)

NOTHING_HEARD = {
    NothingHeard.QUIET: "The bus is quiet: no frames and no errors. Check that its devices are on "
    "and the wiring, then try again.",
    NothingHeard.ONLY_ERRORS: "Something is on the bus, but no bitrate gives readable frames. "
    "Check the wiring and the termination. The bus may also use a bitrate that isn't in the list.",
    NothingHeard.UNKNOWN: "No frames heard at any bitrate. Check that the bus has traffic, then "
    "try again.",
}


class Autodetect(QPushButton):
    """Runs the detection on its own thread. While it does, the button stops it and the adapter's
    port is taken."""

    state_changed = Signal()

    def __init__(self) -> None:
        super().__init__("Autodetect")
        self.setToolTip(HINT)
        self.port_name: str | None = None
        self.found: DetectedBitrates | NothingHeard | None = None
        self.error = ""
        self.was_stopped = False
        self.trying_bitrate: int | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.clicked.connect(self._toggle)

    @property
    def is_running(self) -> bool:
        return self._thread is not None

    def refresh(self) -> None:
        if self._thread and not self._thread.is_alive():
            self._thread = None
            self.was_stopped = self._stop.is_set()
            self.setText("Autodetect")
            self.setEnabled(True)
            self.state_changed.emit()

    def stop_and_wait(self) -> None:
        """So that the adapter leaves the bus before the app closes."""
        if self._thread:
            self._stop.set()
            self._thread.join(timeout=5)

    def _toggle(self) -> None:
        if self._thread:
            self._stop.set()
            self.setEnabled(False)
            return
        self.found, self.error, self.trying_bitrate = None, "", None
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(self.port_name,), name="autodetect", daemon=True
        )
        self._thread.start()
        self.setText("Cancel")
        self.state_changed.emit()

    def _run(self, port_name: str) -> None:
        try:
            self.found = detect_bitrates(port_name, self._stop, self._report)
        except BusError as error:
            self.error = str(error)
        except Exception:
            logger.exception("Autodetection on %s stopped on an unexpected error.", port_name)
            self.error = "Unexpected error. The details are in the console."

    def _report(self, bitrate: int) -> None:
        self.trying_bitrate = bitrate
