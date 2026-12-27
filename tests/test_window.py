import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from can_monitor.buses.bus import BusError, BusHealth, BusState, LineError, Mode
from can_monitor.buses.simulated import SimulatedBus
from can_monitor.buses.vendor import VendorAdapter
from can_monitor.database.fields import SIGNAL_FIELDS
from can_monitor.ui import main_window
from can_monitor.ui.main_window import SIMULATED, SIMULATED_FULL, MainWindow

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


def test_only_what_the_selected_adapter_supports_can_be_chosen(window, monkeypatch):
    leaf = VendorAdapter("kvaser", 0, "Kvaser Leaf", False, (Mode.NORMAL,))
    monkeypatch.setattr(main_window, "list_vendor_adapters", lambda: [leaf])
    window._list_ports()
    window._port.setCurrentIndex(0)
    enabled = [window._mode.model().item(i).isEnabled() for i in range(window._mode.count())]
    assert enabled == [mode is Mode.NORMAL for mode in Mode]
    assert not window._data_bitrate.isEnabled()
    assert window._mode.currentData() is Mode.LISTEN_ONLY  # Not switched behind the user's back.
    window._list_ports()
    assert window._port.currentText() == "Kvaser Leaf"
    window._connect.click()
    wait_until(lambda: "no listen only mode" in window._state_label.text())


def test_lines_show_decoded_values_once_a_database_is_open_and_follow_its_edits(window):
    signals = window._ids.HEADERS.index("Signals")
    assert window._views[0].isColumnHidden(signals)
    window.database_editor.open_path(Path(__file__).parent / "data" / "sample.dbc")
    window._port.setCurrentIndex(window._port.findData(SIMULATED_FULL))
    window._connect.click()
    wait_until(lambda: window._ids.rowCount() > 0)
    assert not window._views[0].isColumnHidden(signals)
    assert window._ids.data(window._ids.index(0, 1)) == "EngineData"
    assert "EngineSpeed" in window._ids.data(window._ids.index(0, signals))
    document = window.database_editor.document
    document.set_field(document.database.messages[0].signals[0], SIGNAL_FIELDS[0], "Speed")
    wait_until(lambda: window._ids.data(window._ids.index(0, signals)).startswith("Speed "))
    document.undo()


def test_clicking_a_signal_graphs_it_and_the_frame_list_stays_one_click_away(window):
    window.database_editor.open_path(Path(__file__).parent / "data" / "sample.dbc")
    window._port.setCurrentIndex(window._port.findData(SIMULATED_FULL))
    window._connect.click()
    wait_until(lambda: window._ids.rowCount() > 0)
    view = window._views[0]
    view.clicked.emit(window._ids.index(0, 0))
    window._lower_buttons.button(1).click()
    assert window._views[1].isVisible()
    view.clicked.emit(window._ids.index(1, 0))
    assert [key.name for key in window._graphs.colors] == ["EngineSpeed"]
    assert window._graphs.isVisible()
    window._remove_graphs.click()
    assert not window._graphs.colors


def test_the_monitor_can_decode_with_its_own_file(window):
    window.database_choice.open_file(Path(__file__).parent / "data" / "sample.dbc")
    window._port.setCurrentIndex(window._port.findData(SIMULATED_FULL))
    window._connect.click()
    wait_until(lambda: window._ids.rowCount() > 0)
    assert window._ids.data(window._ids.index(0, 1)) == "EngineData"
    assert window.database_editor.document.path is None
    assert window.log_viewer.database_choice.document is window.database_editor.document


def test_the_bus_load_shows_below_every_tab_while_connected(window):
    assert "not connected" in window._load_label.text()
    connect_simulated(window)
    for i in range(window.pages.count()):
        window.pages.setCurrentIndex(i)
        assert window._load_label.isVisible()
    wait_until(lambda: window._load_label.text().endswith("%"))
    assert window._load_label.text() != "Bus load: 0%"
    window._connect.click()
    wait_until(lambda: "not connected" in window._load_label.text())


def test_bus_errors_are_explained_while_they_last(window, monkeypatch):
    monkeypatch.setattr(
        SimulatedBus, "health", BusHealth(BusState.PASSIVE, LineError.NO_ACK, 128, 0, 7)
    )
    connect_simulated(window)
    window._refresh()
    assert window._bus_figure.text() == "Passive"
    assert "acknowledges" in window._state_label.text()
    wait_until(lambda: window._errors_figure.text() == "7")
    monkeypatch.setattr(SimulatedBus, "health", BusHealth(BusState.OK, LineError.NONE, 0, 0, 7))
    window._refresh()
    assert window._bus_figure.text() == "OK"
    assert window._state_label.text() == "Connected: Simulated bus"
    window._connect.click()
    wait_until(lambda: window._bus_figure.text() == "—")
