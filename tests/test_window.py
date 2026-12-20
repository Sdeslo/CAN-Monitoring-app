import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from can_monitor.buses.bus import BusError
from can_monitor.ui import main_window
from can_monitor.ui.main_window import SIMULATED, MainWindow

TIMEOUT_S = 5


@pytest.fixture
def window():
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    window.show()
    yield window
    window.close()
    app.processEvents()


def wait_until(condition) -> None:
    deadline_s = time.monotonic() + TIMEOUT_S
    while not condition():
        assert time.monotonic() < deadline_s, "The window did not get there in time."
        QApplication.processEvents()
        time.sleep(0.005)


def column(table, index: int) -> set[str]:
    return {table.data(table.index(row, index)) for row in range(table.rowCount())}


def connect_simulated(window: MainWindow) -> None:
    window._port.setCurrentIndex(window._port.findData(SIMULATED))
    window._connect.click()
    wait_until(lambda: window._ids.rowCount() >= 5)


def test_connecting_shows_traffic_and_disconnecting_stops_it(window):
    connect_simulated(window)
    assert {"0C0", "18FF50E5"} <= column(window._ids, 0)
    window._connect.click()
    wait_until(lambda: window._connect.text() == "Connect" and window._connect.isEnabled())
    window._refresh()
    total = window._traffic.total
    time.sleep(0.1)
    assert window._traffic.total == total


def test_the_filter_applies_to_frames_already_received_and_to_new_ones(window):
    connect_simulated(window)
    window._filter_edit.setText("0C0")
    assert column(window._ids, 0) == column(window._trace, 1) == {"0C0"}
    shown = window._trace.rowCount()
    wait_until(lambda: window._trace.rowCount() > shown)
    assert column(window._trace, 1) == {"0C0"}


def test_pause_freezes_the_tables_even_when_the_filter_changes(window):
    connect_simulated(window)
    window._pause.setChecked(True)
    shown, received = window._trace.rowCount(), window._traffic.total
    wait_until(lambda: window._traffic.total > received + 20)
    window._filter_edit.setText("0C0")
    window._filter_edit.setText("")
    assert window._trace.rowCount() == shown


def test_a_failed_connection_shows_why_and_can_be_retried(window, monkeypatch):
    def refuse(port, settings):
        raise BusError("COM9 can't be opened.")

    monkeypatch.setattr(main_window, "open_slcan_bus", refuse)
    window._port.insertItem(0, "COM9", "COM9")
    window._port.setCurrentIndex(0)
    window._connect.click()
    wait_until(lambda: window._state_label.text() == "COM9 can't be opened.")
    assert window._connect.text() == "Connect"
