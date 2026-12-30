import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from can_monitor.core.checks import Check, Goal, Verdict
from can_monitor.core.frame import Frame
from can_monitor.ui.checks_page import RESULT, RUNS, START, CheckDialog
from can_monitor.ui.faults_page import CHECKS
from can_monitor.ui.main_window import SIMULATED, MainWindow
from can_monitor.ui.send_tab import REPEAT

SAMPLE = Path(__file__).parent / "data" / "sample.dbc"
TIMEOUT_S = 5
STATUS = Frame(0.0, 0x200, bytes(2), 2)
HIT_S = 100.0


def run(goal: Goal, before: list[float], after: list[tuple[float, float]], now_s: float) -> Check:
    """A target of 1 in 200 ms. The values after the hit come with their delay in ms."""
    check = Check(goal, "=", 0.2)
    check.update([(HIT_S - 1, value) for value in before], None, HIT_S - 1)
    check.start(1.0)
    check.update([(HIT_S + ms / 1000, value) for ms, value in after], HIT_S, now_s)
    return check


@pytest.mark.parametrize(
    ("goal", "before", "after", "verdict", "after_ms"),
    [
        (Goal.REACH, [0], [(50, 0), (120, 1), (150, 0)], Verdict.PASSED, 120),
        (Goal.REACH, [], [(200, 1)], Verdict.PASSED, 200),
        (Goal.REACH, [0], [(50, 0), (201, 1)], Verdict.FAILED, None),
        (Goal.REACH, [0], [], Verdict.FAILED, None),
        (Goal.REACH, [0, 1], [(50, 1)], Verdict.NOT_VALID, None),
        (Goal.STAY, [1], [(50, 1), (150, 1), (250, 0)], Verdict.PASSED, None),
        (Goal.STAY, [1], [(50, 1), (150, 0)], Verdict.FAILED, 150),
        (Goal.STAY, [1], [], Verdict.FAILED, None),
        (Goal.STAY, [0], [(50, 1)], Verdict.NOT_VALID, None),
    ],
)
def test_verdicts(goal, before, after, verdict, after_ms):
    check = run(goal, before, after, HIT_S + 1)
    assert check.verdict is verdict
    assert check.after_s == (None if after_ms is None else pytest.approx(after_ms / 1000))


def test_no_verdict_before_the_hit_or_while_late_frames_can_still_come():
    check = Check(Goal.REACH, ">", 0.2)
    check.start(10.0)
    check.update([(HIT_S - 5, 3.0)], None, HIT_S + 99)
    assert check.verdict is Verdict.RUNNING
    check.update([], HIT_S, HIT_S + 0.3)
    assert check.verdict is Verdict.RUNNING
    check.update([(HIT_S + 0.19, 11.0)], HIT_S, HIT_S + 0.35)
    assert check.verdict is Verdict.PASSED


def test_a_device_that_did_not_recover_makes_the_next_run_not_valid():
    check = run(Goal.REACH, [0], [(50, 1)], HIT_S + 0.1)
    assert check.verdict is Verdict.PASSED
    check.start(1.0)
    check.update([], HIT_S + 10, HIT_S + 11)
    assert check.verdict is Verdict.NOT_VALID
    check.update([(HIT_S + 12, 0)], None, HIT_S + 12)
    check.start(1.0)
    check.update([(HIT_S + 20.1, 1)], HIT_S + 20, HIT_S + 21)
    assert check.verdict is Verdict.PASSED


@pytest.fixture
def window():
    """Repeats EngineData, with a fault that drops it. The tests play the device's part."""
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    window.show()
    tab = window.send_tab
    tab.database_choice.open_file(SAMPLE)
    window.pages.setCurrentWidget(tab)
    window._refresh()
    template = next(t for t in tab._decoder.templates() if t.name == "EngineData")
    tab.add(template.frame, template.cycle_ms)
    tab.faults.add(template.frame)
    connect(window)
    tab._table.item(0, REPEAT).setCheckState(Qt.Checked)
    yield window
    window.close()
    app.processEvents()


def wait_until(condition) -> None:
    deadline_s = time.monotonic() + TIMEOUT_S
    while not condition():
        assert time.monotonic() < deadline_s, "It did not get there in time."
        QApplication.processEvents()
        time.sleep(0.005)


def connect(window) -> None:
    window._port.setCurrentIndex(window._port.findData(SIMULATED))
    window._connect.click()
    wait_until(lambda: window.send_tab._sender is not None)


def add_brake_check(window, goal: Goal = Goal.REACH) -> None:
    checks, faults = window.send_tab.checks, window.send_tab.faults
    checks.add(faults.lines[0], STATUS, "BrakeLight", goal, "=", "1", 300)


def device_sends(window, brake_light: int, is_sent: bool = False) -> None:
    data = bytes([brake_light << 7, 0])
    window._traffic.add([STATUS._replace(time_s=time.time(), data=data, is_sent=is_sent)])


def result(window) -> str:
    return window.send_tab.checks._table.cellWidget(0, RESULT).text()


def start(window) -> None:
    window.send_tab.checks._table.cellWidget(0, START).click()


def wait_for_hit(window) -> None:
    line = window.send_tab.faults.lines[0]
    wait_until(lambda: line.first_hit_s is not None)
    time.sleep(0.02)


def test_a_reaction_in_time_passes_and_shows_beside_the_fault(window):
    add_brake_check(window)
    device_sends(window, 0)
    total = window._traffic.total
    wait_until(lambda: window.send_tab.checks._seen_total >= total)
    start(window)
    assert result(window) == "Running…"
    wait_for_hit(window)
    device_sends(window, 1)
    wait_until(lambda: result(window) != "Running…")
    assert result(window).startswith("Passed: 1 after ")
    tab = window.send_tab
    assert tab.checks._table.item(0, RUNS).text() == "1 of 1"
    assert tab.faults._table.cellWidget(0, CHECKS).text() == "1 of 1 passed"
    start(window)
    start(window)
    wait_until(lambda: result(window) != "Running…")
    assert result(window) == "Not valid: it was already so before the fault"
    assert tab.checks._table.item(0, RUNS).text() == "1 of 1"


def test_what_the_app_sends_itself_is_no_reaction(window):
    add_brake_check(window)
    device_sends(window, 0)
    start(window)
    wait_for_hit(window)
    device_sends(window, 1, is_sent=True)
    device_sends(window, 0)
    wait_until(lambda: result(window) != "Running…")
    assert result(window) == "Failed: still 0 after 300 ms"


def test_a_run_that_can_not_be_trusted_is_not_valid(window):
    add_brake_check(window, Goal.STAY)
    tab = window.send_tab
    device_sends(window, 1)
    start(window)
    wait_for_hit(window)
    window._traffic.add([STATUS._replace(time_s=time.time(), data=b"\x80\0")])
    window._clear()
    wait_until(lambda: result(window) != "Running…")
    assert "frames were missed" in result(window)
    start(window)
    tab._table.item(0, REPEAT).setCheckState(Qt.Unchecked)
    time.sleep(0.02)
    start(window)
    start(window)
    assert result(window) == "Not valid: the fault hit no frame"
    start(window)
    window._connect.click()
    wait_until(lambda: tab._sender is None)
    assert result(window).startswith("Not valid")


def test_removing_a_fault_removes_its_checks(window):
    add_brake_check(window)
    faults, checks = window.send_tab.faults, window.send_tab.checks
    faults._table.selectRow(0)
    faults._remove()
    assert checks._table.rowCount() == 0 and checks._lines == []


def test_the_dialog_finds_a_signal_and_checks_the_value(window):
    tab = window.send_tab
    decoder = tab._decoder
    engine = tab._entries[0].frame
    signals = {("EngineData", "Gear"): engine, ("Status", "BrakeLight"): STATUS}
    dialog = CheckDialog(tab.checks, tab.faults, signals, decoder)
    dialog._try_accept()
    assert dialog.chosen is None and "Signal" in dialog._error.text()
    dialog._signal.setCurrentText("EngineData.Gear")
    assert [dialog._target.itemText(i) for i in range(4)] == ["Park", "Reverse", "Neutral", "Drive"]
    dialog._target.setCurrentText("99")
    dialog._try_accept()
    assert dialog.chosen is None and "can only hold" in dialog._error.text()
    dialog._target.setCurrentText("Neutral")
    dialog._try_accept()
    assert dialog.chosen[1:] == (engine, "Gear", Goal.REACH, "=", "Neutral", 200)
