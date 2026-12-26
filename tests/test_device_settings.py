from pathlib import Path

import pytest
from PySide6.QtWidgets import QMessageBox
from test_firmware_update import make_elf
from test_window import connect_simulated, wait_until, window  # noqa: F401

from can_monitor.buses.bus import BusError
from can_monitor.ui import device_settings


@pytest.fixture
def tab(window, monkeypatch, tmp_path):  # noqa: F811
    """With our adapter chosen in the Monitor, and an update that only records what it's asked."""
    window._port.insertItem(0, "COM99", "COM99")
    window._port.setCurrentIndex(0)
    window.pages.setCurrentWidget(window.device_settings)
    path = tmp_path / "new.elf"
    path.write_bytes(make_elf())
    window.device_settings.open_firmware(path)
    monkeypatch.setattr(device_settings, "find_programmer", lambda: Path("programmer"))
    monkeypatch.setattr(device_settings, "find_boards", lambda programmer: [])
    window.device_settings.updates = []
    monkeypatch.setattr(
        device_settings,
        "update_firmware",
        lambda programmer, firmware, port, report: window.device_settings.updates.append(port),
    )
    return window.device_settings


def test_only_our_adapter_has_a_termination_to_switch(window, tab):  # noqa: F811
    assert tab._on.isEnabled()
    connect_simulated(window)
    assert not tab._on.isEnabled()
    assert not tab._flash.isEnabled()


def test_switching_the_termination_shows_the_answer(tab, monkeypatch):
    asked = []
    monkeypatch.setattr(device_settings, "set_termination", lambda *a: asked.append(a))
    tab._on.click()
    wait_until(lambda: not tab.is_busy)
    assert asked == [("COM99", True)]
    assert "Switched on" in tab._termination_status.text()

    def refuse(*_):
        raise BusError("Refused.")

    monkeypatch.setattr(device_settings, "set_termination", refuse)
    tab._off.click()
    wait_until(lambda: not tab.is_busy)
    assert tab._termination_status.text() == "Refused."


@pytest.mark.parametrize(
    ("answer", "updates"), [(QMessageBox.Ok, ["COM99"]), (QMessageBox.Cancel, [])]
)
def test_the_firmware_is_only_replaced_after_a_yes(tab, monkeypatch, answer, updates):
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: answer)
    tab._flash.click()
    wait_until(lambda: not tab.is_busy)
    assert tab.updates == updates


def test_the_monitor_cannot_connect_while_the_port_is_taken(window, tab, monkeypatch):  # noqa: F811
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: QMessageBox.Cancel)
    tab._flash.click()
    assert not window._connect.isEnabled()
    wait_until(lambda: not tab.is_busy)
    assert window._connect.isEnabled()
