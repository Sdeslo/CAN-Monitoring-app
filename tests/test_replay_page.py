import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from conftest import write_can_log
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from can_monitor.core.frame import Frame
from can_monitor.ui.main_window import SIMULATED, MainWindow
from can_monitor.ui.replay_page import MESSAGE, NODE, SEND

SAMPLE = Path(__file__).parent / "data" / "sample.dbc"
TIMEOUT_S = 5
ENGINE, STATUS, UNKNOWN, FD = 0x100, 0x200, 0x300, 0x400


@pytest.fixture
def window(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    window.show()
    window.send_tab.database_choice.open_file(SAMPLE)
    window.pages.setCurrentWidget(window.send_tab)
    window._refresh()
    frames = []
    for i in range(20):
        for can_id, size in ((ENGINE, 8), (STATUS, 2), (UNKNOWN, 1), (FD, 64)):
            frames.append((i * 0.01, can_id, False, bytes([i]) * size))
    window.send_tab.replay.open_log(write_can_log(tmp_path / "log.mf4", frames))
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


def sent(window) -> list[Frame]:
    frames, _ = window._traffic.frames_since(0)
    return [frame for frame in frames if frame.is_sent]


def leave_out(page, node: str) -> None:
    page._show_nodes()
    page._node_menu.close()
    next(action for action in page._node_menu.actions() if action.text() == node).trigger()


def test_a_log_is_replayed_without_the_node_under_test(window):
    page = window.send_tab.replay
    texts = [
        (page._table.item(line, MESSAGE).text(), page._table.item(line, NODE).text())
        for line in range(page._table.rowCount())
    ]
    assert texts == [("EngineData", "ECU"), ("Status", "Display"), ("", ""), ("FdBig", "ECU")]
    assert not page._start.isEnabled()
    leave_out(page, "ECU")
    connect(window)
    time.sleep(0.05)
    assert sent(window) == []
    page._start.click()
    assert window.page_buttons.button(1).text() == "Send (1)"
    window.pages.setCurrentIndex(0)
    wait_until(lambda: not page.is_running and len(sent(window)) == 40)
    assert [f.data[0] for f in sent(window) if f.can_id == STATUS] == list(range(20))
    assert {frame.can_id for frame in sent(window)} == {STATUS, UNKNOWN}
    assert window.page_buttons.button(1).text() == "Send"
    assert "Finished" in page._status.text() and "40 frames sent" in page._status.text()


def test_only_the_chosen_time_is_played(window):
    page = window.send_tab.replay
    connect(window)
    page._from.setText("0,05")
    page._to.setText("0.085")
    page._start.click()
    wait_until(lambda: not page.is_running)
    wait_until(lambda: len(sent(window)) == 16)
    assert {frame.data[0] for frame in sent(window)} == {5, 6, 7, 8}


def test_pause_resume_and_stop_all(window):
    page = window.send_tab.replay
    window.send_tab._page_buttons.button(1).click()
    connect(window)
    page._is_looping.setChecked(True)
    page._start.click()
    wait_until(lambda: len(sent(window)) > 100)
    page._pause.click()
    wait_until(lambda: "Paused" in page._status.text())
    time.sleep(0.05)
    QApplication.processEvents()
    count = len(sent(window))
    time.sleep(0.1)
    assert len(sent(window)) == count
    page._pause.click()
    wait_until(lambda: len(sent(window)) > count)
    window.send_tab._stop_all.click()
    assert not page.is_running and "Stopped" in page._status.text()
    time.sleep(0.05)
    count = len(sent(window))
    time.sleep(0.1)
    assert len(sent(window)) == count


def test_a_real_adapter_needs_a_yes_each_time(window, monkeypatch):
    page = window.send_tab.replay
    connect(window)
    window.send_tab.set_simulated(False)
    questions = []
    monkeypatch.setattr(
        QMessageBox, "warning", lambda *args: questions.append(args[2]) or QMessageBox.Cancel
    )
    page._start.click()
    page._start.click()
    time.sleep(0.05)
    assert len(questions) == 2 and "80 frames of 4 different" in questions[0]
    assert not page.is_running and sent(window) == []


def test_disconnecting_ends_the_replay_and_it_does_not_start_again(window):
    page = window.send_tab.replay
    connect(window)
    page._is_looping.setChecked(True)
    page._start.click()
    wait_until(lambda: sent(window))
    window._connect.click()
    wait_until(lambda: not page.is_running and window._connect.isEnabled())
    connect(window)
    time.sleep(0.1)
    assert sent(window) == []


def test_fd_frames_are_left_out_of_a_classic_connection(window):
    page = window.send_tab.replay
    connect(window)
    page._can_send_fd = False
    page._start.click()
    wait_until(lambda: not page.is_running)
    assert FD not in {frame.can_id for frame in sent(window)}
    assert "20 CAN FD frames left out" in page._status.text()


def test_an_id_that_also_repeats_is_pointed_out(window):
    tab, page = window.send_tab, window.send_tab.replay
    connect(window)
    tab.add(Frame(0.0, ENGINE, bytes(8), 8))
    tab._start_all.click()
    page._is_looping.setChecked(True)
    window.send_tab._page_buttons.button(1).click()
    page._start.click()
    wait_until(lambda: "Also repeating in the list above: 100." in page._status.text())


def test_wrong_settings_do_not_start(window):
    page = window.send_tab.replay
    connect(window)
    for box, text in ((page._from, "x"), (page._to, "-1"), (page._from, "5")):
        before = box.text()
        box.setText(text)
        page._start.click()
        assert not page.is_running and page._status.property("kind") == "error"
        box.setText(before)
    page._untick_all.click()
    page._start.click()
    assert not page.is_running and "Tick at least one" in page._status.text()
    assert page._table.item(0, SEND).checkState() == Qt.Unchecked
