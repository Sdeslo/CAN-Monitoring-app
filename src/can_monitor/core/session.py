import logging
import threading
from collections.abc import Callable
from enum import Enum

from can_monitor.buses.bus import Bus, BusError, BusHealth, BusSettings
from can_monitor.core.sender import Sender
from can_monitor.core.traffic import Traffic

logger = logging.getLogger(__name__)
STOP_TIMEOUT_S = 3.0


class SessionState(Enum):
    CONNECTING = "Connecting"
    CONNECTED = "Connected"
    CLOSED = "Disconnected"
    FAILED = "Failed"


class Session:
    """One connection, on its own thread: opening a serial port can block for seconds."""

    def __init__(
        self, open_bus: Callable[[], Bus], traffic: Traffic, settings: BusSettings
    ) -> None:
        self._open_bus = open_bus
        self._traffic = traffic
        self.settings = settings
        self._stop = threading.Event()
        self._bus: Bus | None = None
        self.sender: Sender | None = None
        """While connected in a mode that can send."""
        self.state = SessionState.CONNECTING
        self.error = ""
        self._thread = threading.Thread(target=self._run, name="can-bus", daemon=True)
        self._thread.start()

    @property
    def bus(self) -> Bus | None:
        return self._bus if self.state is SessionState.CONNECTED else None

    @property
    def malformed_count(self) -> int:
        return self._bus.malformed_count if self._bus else 0

    @property
    def health(self) -> BusHealth | None:
        return self._bus.health if self._bus else None

    @property
    def send_problem(self) -> str:
        sender = self.sender
        return (sender.problem or self._bus.send_problem) if sender else ""

    def request_stop(self) -> None:
        self._stop.set()

    def stop(self) -> None:
        self.request_stop()
        self._thread.join(STOP_TIMEOUT_S)

    def _run(self) -> None:
        try:
            self._bus = self._open_bus()
            bus = self._bus
            sender = Sender(bus.send, lambda: bus.unconfirmed_count) if bus.can_send else None
            try:
                self.sender = sender
                self.state = SessionState.CONNECTED
                while not self._stop.is_set():
                    self._traffic.add(self._bus.read())
            finally:
                self.sender = None
                if sender:
                    sender.close()
                self._bus.close()
            self.state = SessionState.CLOSED
        except BusError as error:
            self._fail(str(error))
        except Exception:
            logger.exception("The CAN bus thread stopped on an unexpected error.")
            self._fail("Unexpected error. The details are in the console.")

    def _fail(self, reason: str) -> None:
        self.error = reason
        self.state = SessionState.FAILED
