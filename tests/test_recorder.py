from pathlib import Path

import pytest
from PySide6.QtWidgets import QFileDialog, QMessageBox
from test_window import connect_simulated, wait_until, window  # noqa: F401

from can_monitor.logs.mdf_log import LogFile

SAMPLE = Path(__file__).parent / "data" / "sample.dbc"


@pytest.fixture(autouse=True)
def discard_when_asked(window, monkeypatch):  # noqa: F811
    """A real question would wait for ever when a failed test closes the window."""
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Discard)
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: QMessageBox.Ok)


@pytest.fixture
def dialog(monkeypatch, tmp_path):
    """Answers the save dialog: `answer` is a name, or none to cancel, and a format."""

    class Dialog:
        answer = ("log", "MF4, raw")
        offered: list[str] = []

        def get(self, parent, title, start, filters):
            self.offered = filters.split(";;")
            name, wanted = self.answer
            chosen = next(f for f in self.offered if f.startswith(wanted))
            return (str(tmp_path / name) if name else ""), chosen

    dialog = Dialog()
    monkeypatch.setattr(QFileDialog, "getSaveFileName", dialog.get)
    return dialog


def record_some(window) -> None:  # noqa: F811
    connect_simulated(window)
    window.recorder.action.trigger()
    wait_until(lambda: window.recorder._recording.frame_count > 20)


def test_stopping_saves_every_frame_even_while_paused_and_filtered(
    window,  # noqa: F811
    dialog,
    tmp_path,
):
    window._filter_edit.setText("0C0")
    connect = window._port.findData("simulated")
    window._port.setCurrentIndex(connect)
    window._connect.click()
    wait_until(window.recorder.action.isEnabled)
    window._pause.setChecked(True)
    window.recorder.action.trigger()
    wait_until(lambda: window.recorder._recording.frame_count > 20)
    window.recorder.action.trigger()
    log = LogFile(tmp_path / "log.mf4")
    assert {0x0C0, 0x1A0} <= set(log.frames().ids.tolist())
    log.close()
    assert "Saved" in window.recorder._status.text()


def test_decoded_formats_are_offered_only_with_a_database(window, dialog):  # noqa: F811
    record_some(window)
    window.recorder.action.trigger()
    assert not any("decoded" in label for label in dialog.offered)
    window.database_choice.open_file(SAMPLE)
    window.recorder.save()
    assert sum("decoded signals with sample.dbc" in label for label in dialog.offered) == 2


def test_a_recording_survives_a_cancelled_save_and_a_lost_connection(
    window,  # noqa: F811
    dialog,
    tmp_path,
):
    record_some(window)
    window._connect.click()
    wait_until(lambda: not window.recorder.is_running)
    assert not window.recorder.action.isEnabled()
    dialog.answer = ("", "MF4, raw")
    window.recorder._save.click()
    dialog.answer = ("log", "CSV, raw")
    window.recorder._save.click()
    count = window.recorder._recording.frame_count
    assert len((tmp_path / "log.csv").read_text().splitlines()) == count + 1


def test_an_unsaved_recording_is_not_lost_without_asking(window, dialog, monkeypatch):  # noqa: F811
    asked = []

    def answer(*_):
        asked.append(1)
        return replies.pop(0)

    monkeypatch.setattr(QMessageBox, "question", answer)
    record_some(window)
    replies = [QMessageBox.Cancel]
    window.close()
    assert window.isVisible() and window.recorder.is_running
    replies = [QMessageBox.Discard]
    window.close()
    assert not window.isVisible() and len(asked) == 2
