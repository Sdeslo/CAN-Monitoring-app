import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from can_monitor.core.frame import Frame
from can_monitor.core.session import SessionState
from can_monitor.ui.main_window import SIMULATED, MainWindow
from can_monitor.ui.send_tab import DATA, MESSAGE, PERIOD, RANDOM, REPEAT, SEND, parse_data

SAMPLE = Path(__file__).parent / "data" / "sample.dbc"
TIMEOUT_S = 5


@pytest.fixture
def window():
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    window.show()
    window.send_tab.database_choice.open_file(SAMPLE)
    window.pages.setCurrentWidget(window.send_tab)
    window._refresh()
    yield window
    window.close()
    app.processEvents()


def wait_until(condition) -> None:
    deadline_s = time.monotonic() + TIMEOUT_S
    while not condition():
        assert time.monotonic() < deadline_s, "The window did not get there in time."
        QApplication.processEvents()
        time.sleep(0.005)


def connect(window) -> None:
    window._port.setCurrentIndex(window._port.findData(SIMULATED))
    window._connect.click()
    wait_until(lambda: window.send_tab._sender is not None)


def sent(window, can_id: int) -> list[Frame]:
    frames, _ = window._traffic.frames_since(0)
    return [frame for frame in frames if frame.is_sent and frame.can_id == can_id]


def all_sent(window) -> list[Frame]:
    frames, _ = window._traffic.frames_since(0)
    return [frame for frame in frames if frame.is_sent]


def add(window, name: str) -> None:
    template = next(t for t in window.send_tab._decoder.templates() if t.name == name)
    window.send_tab.add(template.frame, template.cycle_ms)


def value_field(tab, name: str):
    for line in range(tab._signals.rowCount()):
        if tab._signals.item(line, 0).text() == name:
            editor = tab._signals.cellWidget(line, 1)
            return editor.lineEdit() if hasattr(editor, "lineEdit") else editor
    raise AssertionError(name)


def type_value(tab, name: str, text: str) -> None:
    field = value_field(tab, name)
    field.setText(text)
    field.editingFinished.emit()


def test_a_message_is_sent_once_with_its_values_and_shows_in_the_monitor(window):
    tab = window.send_tab
    add(window, "EngineData")
    type_value(tab, "EngineSpeed", "2500")
    type_value(tab, "Gear", "Drive")
    assert tab._table.item(0, DATA).text() == "10 27 28 03 00 00 00 00"
    assert not tab._table.cellWidget(0, SEND).isEnabled()
    connect(window)
    assert sent(window, 0x100) == []
    tab._table.cellWidget(0, SEND).click()
    wait_until(lambda: sent(window, 0x100))
    assert [frame.data.hex() for frame in sent(window, 0x100)] == ["1027280300000000"]


def test_a_value_changes_while_repeating_and_stop_all_ends_it(window):
    tab = window.send_tab
    add(window, "EngineData")
    connect(window)
    tab._table.item(0, REPEAT).setCheckState(Qt.Checked)
    wait_until(lambda: len(sent(window, 0x100)) > 3)
    assert window.page_buttons.button(1).text() == "Send (1)"
    type_value(tab, "EngineSpeed", "2500")
    wait_until(lambda: sent(window, 0x100)[-1].data[:2] == b"\x10\x27")
    tab._stop_all.click()
    time.sleep(0.05)
    count = len(sent(window, 0x100))
    time.sleep(0.1)
    assert len(sent(window, 0x100)) == count
    assert tab._table.item(0, REPEAT).checkState() == Qt.Unchecked


def test_reconnecting_does_not_start_repeating_again(window):
    tab = window.send_tab
    add(window, "EngineData")
    connect(window)
    tab._table.item(0, REPEAT).setCheckState(Qt.Checked)
    window._connect.click()
    wait_until(lambda: window._session.state is SessionState.CLOSED and tab._sender is None)
    assert tab._table.item(0, REPEAT).checkState() == Qt.Unchecked
    wait_until(lambda: window._connect.isEnabled())
    connect(window)
    time.sleep(0.1)
    assert sent(window, 0x100) == []


def test_a_wrong_value_changes_nothing_and_says_why(window):
    tab = window.send_tab
    add(window, "EngineData")
    before = tab._table.item(0, DATA).text()
    type_value(tab, "EngineSpeed", "99999")
    assert "can only hold" in tab._error.text()
    assert value_field(tab, "EngineSpeed").text() == "0.00"
    tab._table.item(0, DATA).setText("1")
    tab._table.item(0, PERIOD).setText("0")
    assert tab._table.item(0, DATA).text() == before
    assert tab._table.item(0, PERIOD).text() == "10"


def test_the_multiplexer_changes_which_signals_are_offered(window):
    tab = window.send_tab
    add(window, "J1939Like")

    def names() -> list[str]:
        return [tab._signals.item(i, 0).text() for i in range(tab._signals.rowCount())]

    assert names() == ["Mux", "ValueA"]
    type_value(tab, "Mux", "1")
    assert names() == ["Mux", "ValueB"]


def test_removing_a_message_stops_it(window):
    tab = window.send_tab
    add(window, "EngineData")
    connect(window)
    tab._table.item(0, REPEAT).setCheckState(Qt.Checked)
    wait_until(lambda: sent(window, 0x100))
    tab._remove()
    time.sleep(0.05)
    count = len(sent(window, 0x100))
    time.sleep(0.1)
    assert len(sent(window, 0x100)) == count and tab._table.rowCount() == 0


def test_raw_data_is_checked():
    assert parse_data("02 01 0c", is_fd=False) == b"\2\1\x0c"
    assert len(parse_data("00" * 12, is_fd=True)) == 12
    for text, is_fd in (("0", False), ("xx", False), ("00" * 9, False), ("00" * 9, True)):
        with pytest.raises(ValueError):
            parse_data(text, is_fd)


def test_a_load_test_fills_the_simulated_bus_and_stop_all_ends_it(window):
    tab, load = window.send_tab, window.send_tab.load_test
    connect(window)
    load._load.setText("20")
    load._start.click()
    wait_until(lambda: len({frame.can_id for frame in all_sent(window)}) > 50)
    assert all(0x500 <= frame.can_id <= 0x5FF for frame in all_sent(window))
    assert window.page_buttons.button(1).text() == "Send (1)"
    tab._stop_all.click()
    time.sleep(0.05)
    count = len(all_sent(window))
    time.sleep(0.1)
    assert len(all_sent(window)) == count and not load.is_running


def test_a_load_on_a_real_adapter_needs_a_yes(window, monkeypatch):
    load = window.send_tab.load_test
    connect(window)
    load.is_simulated = False
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: QMessageBox.Cancel)
    load._start.click()
    time.sleep(0.05)
    assert not load.is_running and all_sent(window) == []


def test_a_load_with_wrong_settings_does_not_start(window):
    load = window.send_tab.load_test
    connect(window)
    for box, text in ((load._load, "0"), (load._high_id, "800"), (load._high_bytes, "9")):
        before = box.text()
        box.setText(text)
        load._start.click()
        assert not load.is_running and "Must be from" in load._status.text()
        box.setText(before)


def add_node(tab, name: str) -> None:
    tab._show_nodes()
    tab._node_menu.close()
    next(a for a in tab._node_menu.actions() if a.text().startswith(name)).trigger()


def test_a_node_adds_its_messages_once_and_they_start_together(window):
    tab = window.send_tab
    add(window, "EngineData")
    add_node(tab, "ECU")
    add_node(tab, "ECU")
    names = [tab._table.item(row, MESSAGE).text() for row in range(tab._table.rowCount())]
    assert names == ["EngineData", "J1939Like", "FdBig"]
    connect(window)
    time.sleep(0.05)
    assert all_sent(window) == []
    tab._start_all.click()
    wait_until(lambda: {f.can_id for f in all_sent(window)} == {0x100, 0x18FEF0E5, 0x400})
    assert window.page_buttons.button(1).text() == "Send (3)"


def test_random_values_change_each_time_and_the_typed_ones_come_back(window):
    tab = window.send_tab
    add_node(tab, "ECU")
    type_value(tab, "EngineSpeed", "2500")
    typed = tab._table.item(0, DATA).text()
    connect(window)
    tab._start_all.click()
    tab._randomize_all.click()
    assert not value_field(tab, "EngineSpeed").isEnabled()
    wait_until(lambda: len({frame.data for frame in sent(window, 0x100)}) > 5)
    tab._randomize_all.click()
    assert tab._table.item(0, DATA).text() == typed
    wait_until(lambda: sent(window, 0x100)[-1].data == bytes.fromhex(typed))


def test_random_values_on_a_real_adapter_need_one_yes(window, monkeypatch):
    tab, answers = window.send_tab, []
    add_node(tab, "ECU")
    connect(window)
    tab.load_test.is_simulated = False
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: answers.append(1) or QMessageBox.Cancel)
    tab._randomize_all.click()
    assert answers == []
    tab._start_all.click()
    tab._table.item(0, REPEAT).setCheckState(Qt.Checked)
    tab._table.cellWidget(0, SEND).click()
    time.sleep(0.05)
    assert len(answers) == 3 and all_sent(window) == []
    assert tab._table.item(0, REPEAT).checkState() == Qt.Unchecked
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: answers.append(1) or QMessageBox.Ok)
    tab._start_all.click()
    tab._table.cellWidget(0, SEND).click()
    wait_until(lambda: all_sent(window))
    assert len(answers) == 4


def test_a_random_message_stops_when_its_dbc_file_goes(window, tmp_path):
    tab = window.send_tab
    add(window, "EngineData")
    connect(window)
    tab._table.item(0, RANDOM).setCheckState(Qt.Checked)
    tab._table.item(0, REPEAT).setCheckState(Qt.Checked)
    wait_until(lambda: sent(window, 0x100))
    other = tmp_path / "other.dbc"
    other.write_text('VERSION ""\nBU_: A\n')
    tab.database_choice.open_file(other)
    wait_until(lambda: tab._table.item(0, REPEAT).checkState() == Qt.Unchecked)
    time.sleep(0.05)
    count = len(sent(window, 0x100))
    time.sleep(0.05)
    assert len(sent(window, 0x100)) == count
    assert not tab._table.item(0, RANDOM).flags() & Qt.ItemIsEnabled
