import json
import os
import shutil
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from conftest import write_can_log
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from can_monitor.core.checks import Goal
from can_monitor.core.frame import Frame
from can_monitor.core.send_setup import (
    SavedCheck,
    SavedFault,
    SavedMessage,
    SavedReplay,
    SendSetup,
    read_setup,
    write_setup,
)
from can_monitor.ui.main_window import SIMULATED, MainWindow
from can_monitor.ui.send_tab import DATA, RANDOM, REPEAT

SAMPLE = Path(__file__).parent / "data" / "sample.dbc"
TIMEOUT_S = 5


def full_setup(folder: Path) -> SendSetup:
    return SendSetup(
        folder / "sample.dbc",
        [
            SavedMessage(Frame(0.0, 0x100, bytes(range(8)), 8), 10, True),
            SavedMessage(Frame(0.0, 0x18FEF0E5, b"", 0, is_extended=True), 250),
            SavedMessage(
                Frame(0.0, 0x400, bytes(64), 64, is_fd=True, has_bit_rate_switch=True), 100
            ),
        ],
        SavedReplay(folder / "log.mf4", "Channel 0", ((0x200, False),), "0", "0.500", 2.0, True),
        [
            SavedFault(0x100, False, None, 1, 500),
            SavedFault(0x100, False, "CoolantTemp", 10, None),
            SavedFault(0x18FEF0E5, True, 7, 1, None),
        ],
        [SavedCheck(1, 0x200, False, "BrakeLight", Goal.STAY, "≤", "0", 300)],
    )


def test_a_setup_reads_back_the_same_also_after_moving_its_folder(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    setup = full_setup(first.resolve())
    write_setup(first / "bench.cansetup", setup)
    assert read_setup(first / "bench.cansetup") == setup
    assert str(tmp_path.name) not in (first / "bench.cansetup").read_text(encoding="utf-8")
    first.rename(second)
    assert read_setup(second / "bench.cansetup") == full_setup(second.resolve())


def test_a_file_elsewhere_keeps_its_whole_path(tmp_path):
    folder = tmp_path / "setups"
    folder.mkdir()
    database = (tmp_path / "other.dbc").resolve()
    write_setup(folder / "bench.cansetup", SendSetup(database))
    assert read_setup(folder / "bench.cansetup").database == database


@pytest.mark.parametrize(
    ("place", "value", "reason"),
    [
        (("version",), 2, "newer version"),
        (("version",), "1", "isn't a setup file"),
        (("messages",), {}, "messages isn't a list"),
        (("messages", 0, "id"), "800", "id can't be 800"),
        (("messages", 0, "data"), "00 " * 9, "9 bytes"),
        (("messages", 0, "period_ms"), 0, "period_ms"),
        (("messages", 0, "random"), 1, "random"),
        (("replay", "speed"), 0, "speed"),
        (("faults", 0, "every"), True, "every"),
        (("faults", 2, "checksum"), 64, "checksum"),
        (("checks", 0, "fault"), 3, "fault"),
        (("checks", 0, "comparison"), "~", "comparison"),
        (("checks", 0, "window_ms"), None, "window_ms"),
    ],
)
def test_a_damaged_file_is_refused_and_says_why(tmp_path, place, value, reason):
    path = tmp_path / "bench.cansetup"
    write_setup(path, full_setup(tmp_path))
    content = json.loads(path.read_text(encoding="utf-8"))
    item = content
    for key in place[:-1]:
        item = item[key]
    item[place[-1]] = value
    path.write_text(json.dumps(content), encoding="utf-8")
    with pytest.raises(ValueError, match=reason):
        read_setup(path)


def test_other_files_are_refused(tmp_path):
    path = tmp_path / "bench.cansetup"
    for data in (b"", b"[]", b"\xff\xfe\0", b'{"version": 1, "messages": [{}]}'):
        path.write_bytes(data)
        with pytest.raises(ValueError, match="bench.cansetup is"):
            read_setup(path)
    with pytest.raises(ValueError, match="can't be read"):
        read_setup(tmp_path / "missing.cansetup")


@pytest.fixture
def window():
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    window.show()
    window.pages.setCurrentWidget(window.send_tab)
    window._refresh()
    yield window
    window.send_tab.setup_menu._path = None
    window.close()
    app.processEvents()


@pytest.fixture
def bench(tmp_path) -> Path:
    """A folder with a setup, its DBC file and its log."""
    folder = tmp_path.resolve()
    shutil.copy(SAMPLE, folder / "sample.dbc")
    frames = [(i * 0.1, can_id, False, b"\1\2") for i in range(6) for can_id in (0x200, 0x300)]
    write_can_log(folder / "log.mf4", frames)
    write_setup(folder / "bench.cansetup", full_setup(folder))
    return folder / "bench.cansetup"


def wait_until(condition) -> None:
    deadline_s = time.monotonic() + TIMEOUT_S
    while not condition():
        assert time.monotonic() < deadline_s, "The window did not get there in time."
        QApplication.processEvents()
        time.sleep(0.005)


def test_opening_a_setup_brings_everything_back_and_sends_nothing(window, bench):
    tab = window.send_tab
    window._port.setCurrentIndex(window._port.findData(SIMULATED))
    window._connect.click()
    wait_until(lambda: tab._sender is not None)
    tab.add(Frame(0.0, 0x111, b"", 0))
    tab._start_all.click()
    tab.setup_menu.open_path(bench)
    assert tab.setup() == full_setup(bench.parent)
    assert tab.setup_menu.text() == "bench" and not tab.setup_menu.is_modified
    assert tab._table.item(0, RANDOM).checkState() == Qt.Checked
    time.sleep(0.05)
    total = window._traffic.total
    time.sleep(0.3)
    frames, _ = window._traffic.frames_since(total)
    assert frames and not any(frame.is_sent for frame in frames)
    assert tab._table.item(0, REPEAT).checkState() == Qt.Unchecked
    assert tab.faults.active_count == 0 and not tab.replay.is_running


def test_changes_show_and_saving_keeps_them(window, bench):
    menu, tab = window.send_tab.setup_menu, window.send_tab
    menu.open_path(bench)
    tab._table.item(1, DATA).setText("AB")
    tab.replay._untick_all.click()
    menu.refresh()
    assert menu.text() == "bench *"
    assert menu.save() and menu.text() == "bench"
    menu.new()
    assert tab.setup() == SendSetup(bench.parent / "sample.dbc") and menu.text() == "Setup…"
    menu.open_path(bench)
    assert tab._table.item(1, DATA).text() == "AB"
    assert {key[0] for key in tab.setup().replay.left_out} == {0x200, 0x300}


def test_missing_files_are_named_and_the_rest_still_opens(window, bench, monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: shown.append(args[2]))
    (bench.parent / "sample.dbc").unlink()
    (bench.parent / "log.mf4").unlink()
    window.send_tab.setup_menu.open_path(bench)
    assert len(shown) == 1 and "sample.dbc" in shown[0] and "log.mf4" in shown[0]
    setup = window.send_tab.setup()
    assert len(setup.messages) == len(setup.faults) == 3 and len(setup.checks) == 1
    assert not setup.messages[0].is_random


def test_a_damaged_setup_leaves_the_current_one_alone(window, bench, monkeypatch):
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: None)
    window.send_tab.add(Frame(0.0, 0x111, b"", 0))
    before = window.send_tab.setup()
    bench.write_text("{}")
    window.send_tab.setup_menu.open_path(bench)
    assert window.send_tab.setup() == before


def test_unsaved_changes_are_asked_about(window, bench, monkeypatch):
    menu, tab = window.send_tab.setup_menu, window.send_tab
    answers = []
    monkeypatch.setattr(QMessageBox, "question", lambda *_: answers.pop(0))
    tab.add(Frame(0.0, 0x111, b"", 0))
    assert menu.confirm_discard(is_closing=True)
    answers[:] = [QMessageBox.Cancel]
    menu.new()
    assert len(tab._entries) == 1
    answers[:] = [QMessageBox.Save]
    chosen = bench.parent / "mine"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(chosen), ""))
    menu.new()
    assert tab._entries == [] and answers == []
    assert read_setup(bench.parent / "mine.cansetup").messages[0].frame.can_id == 0x111
    menu.open_path(bench)
    tab._table.item(1, DATA).setText("AB")
    answers[:] = [QMessageBox.Cancel]
    assert not menu.confirm_discard(is_closing=True)
