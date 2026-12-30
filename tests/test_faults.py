import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from conftest import write_can_log
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from can_monitor.core.faults import Fault
from can_monitor.core.frame import Frame
from can_monitor.core.replay import LoggedFrames, Replay
from can_monitor.core.sender import LOAD_KEY, REPLAY_KEY, Sender
from can_monitor.database.document import Document
from can_monitor.database.live import LiveDecoder
from can_monitor.ui.faults_page import START, FaultDialog
from can_monitor.ui.main_window import SIMULATED, MainWindow
from can_monitor.ui.send_tab import REPEAT

SAMPLE = Path(__file__).parent / "data" / "sample.dbc"
TIMEOUT_S = 5
FRAME = Frame(0.0, 0x100, bytes([1, 2, 3, 4]), 4)


def wait_until(condition) -> None:
    deadline_s = time.monotonic() + TIMEOUT_S
    while not condition():
        assert time.monotonic() < deadline_s, "It did not get there in time."
        QApplication.processEvents()
        time.sleep(0.005)


def test_a_drop_hits_only_its_message_one_in_n_until_its_end():
    fault = Fault(0x100, False, every=3, duration_s=1.0)
    fault.start(10.0)
    others = (FRAME._replace(can_id=0x101), FRAME._replace(is_extended=True))
    assert [fault.apply(frame, 10.0) for frame in others] == list(others)
    dropped = [fault.apply(FRAME, 10.5) is None for _ in range(7)]
    assert dropped == [True, False, False, True, False, False, True]
    assert fault.apply(FRAME, 11.0) is FRAME and fault.is_over(11.0)
    assert fault.hit_count == 3


def test_a_wrong_checksum_changes_its_bits_and_nothing_else():
    fault = Fault(0x100, False, b"\0\0\x0f")
    fault.start(0.0)
    assert fault.apply(FRAME, 1.0) == FRAME._replace(data=bytes([1, 2, 3 ^ 0x0F, 4]))
    short = FRAME._replace(data=b"\1\2", length=2)
    assert fault.apply(short, 1.0) is short and fault.hit_count == 1


def test_the_inverted_bits_are_those_of_the_signal():
    decoder = LiveDecoder(Document.open(SAMPLE))
    for template in decoder.templates():
        for name in decoder.signal_names(template.frame):
            frame = decoder.random_frame(template.frame)
            before = decoder.physical_values(frame)
            if name not in before or "Mux" in before:
                continue
            fault = Fault(frame.can_id, frame.is_extended, decoder.signal_bits(frame, name))
            fault.start(0.0)
            after = decoder.physical_values(fault.apply(frame, 0.0))
            changed = {n for n in before if not np.array_equal(before[n], after[n], equal_nan=True)}
            assert changed == {name}
    assert decoder.signal_bits(FRAME, "Missing") is None


def test_faults_reach_repeats_and_replays_but_not_the_load():
    sent = []
    sender = Sender(sent.append)
    fault = Fault(0x100, False)
    sender.start_fault(fault)
    log = LoggedFrames(
        np.array([0.0, 0.001]),
        np.array([0x100, 0x200], dtype=np.uint32),
        np.ones(2, dtype=np.uint8),
        np.zeros(2, dtype=np.uint8),
        np.zeros(2, dtype=np.uint8),
        ["Channel 1"],
        np.arange(2),
        b"\1\2",
    )
    replay = Replay(log, [0, 1], 0.0, 0.001)
    sender.start_replay(replay)
    sender.repeat("a", FRAME, 0.002)
    wait_until(lambda: replay.is_finished and sender.dropped_counts["a"] > 3)
    assert {frame.can_id for frame in sent} == {0x200}
    assert sender.dropped_counts[REPLAY_KEY] == sender.counts[REPLAY_KEY] == 1
    assert sender.counts["a"] == 0
    sender.stop_fault(fault)
    wait_until(lambda: sender.counts["a"] > 3)
    sender.stop_all()
    sender.start_fault(fault)
    sender.start_load(lambda: FRAME, lambda frame: 0.001)
    wait_until(lambda: sender.counts[LOAD_KEY] > 3)
    sender.close()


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


def connect(window) -> None:
    window._port.setCurrentIndex(window._port.findData(SIMULATED))
    window._connect.click()
    wait_until(lambda: window.send_tab._sender is not None)


def sent(window) -> list[Frame]:
    frames, _ = window._traffic.frames_since(0)
    return [frame for frame in frames if frame.is_sent and frame.can_id == 0x100]


def repeat_engine_data(window) -> None:
    tab = window.send_tab
    template = next(t for t in tab._decoder.templates() if t.name == "EngineData")
    tab.add(template.frame, template.cycle_ms)
    connect(window)
    tab._table.item(0, REPEAT).setCheckState(Qt.Checked)


def test_a_drop_ends_by_itself_even_on_another_tab(window):
    repeat_engine_data(window)
    faults = window.send_tab.faults
    faults.add(FRAME, duration_ms=300)
    button = faults._table.cellWidget(0, START)
    wait_until(lambda: len(sent(window)) > 3)
    button.click()
    assert button.text() == "Stop"
    assert window.send_tab._faults_button.text() == "Faults (1)"
    window.pages.setCurrentIndex(0)
    time.sleep(0.05)
    QApplication.processEvents()
    count = len(sent(window))
    time.sleep(0.1)
    assert len(sent(window)) == count
    wait_until(lambda: len(sent(window)) > count + 3)
    wait_until(lambda: button.text() == "Start")
    assert window.send_tab._faults_button.text() == "Faults"


def test_a_checksum_signal_is_broken_until_stop_all(window):
    repeat_engine_data(window)
    faults = window.send_tab.faults
    faults.add(FRAME, "CoolantTemp", every=2)
    faults._table.cellWidget(0, START).click()
    wait_until(lambda: {frame.data[2] for frame in sent(window)} == {40, 0xFF ^ 40})
    window.send_tab._stop_all.click()
    assert faults.active_count == 0 and window.send_tab._sender._faults == ()


def test_faults_on_a_real_adapter_need_one_yes(window, monkeypatch):
    repeat_engine_data(window)
    window.send_tab.set_simulated(False)
    faults, answers = window.send_tab.faults, [QMessageBox.Cancel, QMessageBox.Ok]
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: answers.pop(0))
    faults.add(FRAME)
    button = faults._table.cellWidget(0, START)
    button.click()
    assert faults.active_count == 0
    for expected in (1, 0, 1):
        button.click()
        assert faults.active_count == expected
    window._connect.click()
    wait_until(lambda: window.send_tab._sender is None)
    assert faults.active_count == 0 and not button.isEnabled()


def test_the_dialog_offers_the_checksum_and_checks_what_is_typed(window, tmp_path):
    tab = window.send_tab
    tab.replay.open_log(write_can_log(tmp_path / "log.mf4", [(0.0, 0x300, False, b"\1\2")]))
    assert [frame.can_id for frame in tab.faults._messages()] == [0x300]
    document = Document.open(SAMPLE)
    document.database.messages[0].signals[1].name = "EngineCRC"
    decoder = LiveDecoder(document)
    dialog = FaultDialog(tab.faults, [FRAME, Frame(0, 0x300, b"\1\2", 2)], decoder)
    dialog._kind.setCurrentIndex(1)
    assert dialog._checksum.currentData() == "EngineCRC"
    dialog._message.setCurrentIndex(1)
    dialog._try_accept()
    assert dialog.chosen is None and "Checksum in" in dialog._error.text()
    dialog._checksum.setCurrentIndex(dialog._checksum.findText("Byte 1"))
    dialog._every.setText("0")
    dialog._try_accept()
    assert dialog.chosen is None and "One frame in" in dialog._error.text()
    dialog._every.setText("10")
    dialog._duration.setText("500")
    dialog._try_accept()
    assert dialog.chosen[0].can_id == 0x300 and dialog.chosen[1:] == (1, 10, 500)
