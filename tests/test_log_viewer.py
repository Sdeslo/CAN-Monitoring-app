import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from conftest import write_can_log
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from can_monitor.database import fields
from can_monitor.ui.main_window import MainWindow

SAMPLE = Path(__file__).parent / "data" / "sample.dbc"
FRAMES = [
    (0.0, 0x100, False, bytes([40, 0, 90, 1, 0, 0, 0, 0])),
    (0.1, 0x100, False, bytes([80, 0, 91, 3, 0, 0, 0, 0])),
    (0.2, 0x7AB, False, bytes(2)),
]


@pytest.fixture
def window(tmp_path: Path):
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    path = tmp_path / "sample.dbc"
    path.write_bytes(SAMPLE.read_bytes())
    window.database_editor.open_path(path)
    window.show()
    window.log_viewer.open_log(write_can_log(tmp_path / "log.mf4", FRAMES))
    window._tabs.setCurrentWidget(window.log_viewer)
    app.processEvents()
    yield window
    window.database_editor.document._saved_at = len(window.database_editor.document._undo)
    window.close()
    app.processEvents()


def labels(viewer) -> list[str]:
    return [viewer._list.item(row).text() for row in range(viewer._list.count())]


def check(viewer, label: str) -> None:
    viewer._list.findItems(label, Qt.MatchExactly)[0].setCheckState(Qt.Checked)


def test_a_log_is_decoded_with_the_editor_database_and_a_checked_signal_is_plotted(window):
    viewer = window.log_viewer
    assert "EngineSpeed (EngineData)" in labels(viewer)
    assert "3 CAN frames, 2 decoded with sample.dbc" in viewer._status.text()
    assert "IDs the database doesn't have: 7AB" in viewer._status.text()
    check(viewer, "EngineSpeed (EngineData)")
    (curve,) = viewer._plots[0].listDataItems()
    times, values = curve.getOriginalDataset()
    assert times.tolist() == [0.0, 0.1]
    assert values.tolist() == [10.0, 20.0]  # Raw 40 and 80, factor 0.25.


def test_a_change_in_the_database_editor_shows_when_coming_back_to_the_log(window):
    viewer, editor = window.log_viewer, window.database_editor
    window._tabs.setCurrentWidget(editor)
    signal = editor.document.database.get_message_by_name("EngineData").signals[0]
    editor.document.set_field(signal, fields.SIGNAL_FIELDS[0], "Speed")
    window._tabs.setCurrentWidget(viewer)
    QApplication.processEvents()
    assert "Speed (EngineData)" in labels(viewer)
    assert "EngineSpeed (EngineData)" not in labels(viewer)


def test_value_names_label_the_graph_of_their_signal(window):
    viewer = window.log_viewer
    check(viewer, "Gear (EngineData)")
    ticks = viewer._plots[0].getAxis("left")._tickLevels
    assert (3, "Drive (3)") in ticks[0]


def test_one_graph_holds_every_checked_signal(window):
    viewer = window.log_viewer
    viewer._layout_choice.setCurrentText("One graph")
    check(viewer, "EngineSpeed (EngineData)")
    check(viewer, "CoolantTemp (EngineData)")
    assert len(viewer._plots) == 1
    assert len(viewer._plots[0].listDataItems()) == 2


def test_each_graph_shows_its_unit_on_the_value_axis(window):
    viewer = window.log_viewer
    check(viewer, "EngineSpeed (EngineData)")
    check(viewer, "CoolantTemp (EngineData)")
    units = [plot.getAxis("left").labelText for plot in viewer._plots]
    assert units == ["degC", "rpm"]


def test_a_signal_decoded_by_the_logger_takes_the_database_value_table(window, tmp_path):
    import numpy as np

    viewer = window.log_viewer
    times = np.array([0.0, 1.0])
    log = write_can_log(tmp_path / "decoded.mf4", [], {"Gear": (times, np.array([1.0, 3.0]), "")})
    viewer.open_log(log)
    assert "value names from sample.dbc" in viewer._status.text()
    check(viewer, "Gear (Decoded)")
    ticks = viewer._plots[0].getAxis("left")._tickLevels
    assert (3, "Drive (3)") in ticks[0]
