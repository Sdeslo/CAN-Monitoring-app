import os
from pathlib import Path

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from cantools.database.can import Signal
from cantools.database.conversion import BaseConversion
from conftest import write_can_log
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from can_monitor.database import fields
from can_monitor.database.fields import physical_value_names
from can_monitor.ui import theme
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
    window.pages.setCurrentWidget(window.log_viewer)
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
    window.pages.setCurrentWidget(editor)
    signal = editor.document.database.get_message_by_name("EngineData").signals[0]
    editor.document.set_field(signal, fields.SIGNAL_FIELDS[0], "Speed")
    window.pages.setCurrentWidget(viewer)
    QApplication.processEvents()
    assert "Speed (EngineData)" in labels(viewer)
    assert "EngineSpeed (EngineData)" not in labels(viewer)


def test_value_names_label_the_graph_of_their_signal(window):
    viewer = window.log_viewer
    check(viewer, "Gear (EngineData)")
    ticks = viewer._plots[0].getAxis("left")._tickLevels
    assert ticks[0] == [(0, "Reverse (1)"), (1, "Drive (3)")]


def test_one_graph_holds_every_checked_signal(window):
    viewer = window.log_viewer
    viewer._layout_choice.setCurrentText("One graph")
    check(viewer, "EngineSpeed (EngineData)")
    check(viewer, "CoolantTemp (EngineData)")
    assert len(viewer._plots) == 1
    assert len(viewer._plots[0].listDataItems()) == 2


def test_rescale_shows_all_of_every_signal_even_when_the_first_one_is_shorter(window, tmp_path):
    viewer = window.log_viewer
    data = bytes([40, 0, 90, 0, 0, 0, 0, 0])
    frames = [(0.0, 0x100, False, data), (0.1, 0x100, False, data)]
    frames += [(time_s, 0x200, False, bytes([value, 0])) for time_s, value in ((0.0, 1), (9.0, 5))]
    viewer.open_log(write_can_log(tmp_path / "uneven.mf4", frames))
    assert not viewer.rescale.isEnabled()
    check(viewer, "CoolantTemp (EngineData)")
    check(viewer, "Counter (Status)")
    first, second = viewer._plots
    first.setXRange(0.02, 0.03)
    second.setYRange(500, 600)
    QApplication.processEvents()
    viewer.rescale.trigger()
    QApplication.processEvents()
    for plot in viewer._plots:
        (low, high), _ = plot.viewRange()
        assert low <= 0 and high >= 9
    low, high = second.viewRange()[1]
    assert low <= 1 and high >= 5 and high < 100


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
    assert ticks[0] == [(0, "Reverse (1)"), (1, "Drive (3)")]


def test_the_colours_can_change_while_signals_are_plotted(window):
    app = QApplication.instance()
    check(window.log_viewer, "EngineSpeed (EngineData)")
    palette = app.palette()
    try:
        for colors in (theme.LIGHT, theme.DARK):
            theme.use_colors(app, colors)
            app.processEvents()
            background = window.log_viewer._graphs.backgroundBrush().color()
            assert background.name() == colors.surface
    finally:
        app.setStyleSheet("")
        app.setPalette(palette)
        app.processEvents()
    assert len(window.log_viewer._plots) == 1


def axis_texts(plot) -> set[str]:
    """The labels really drawn on the left axis."""
    axis = plot.getAxis("left")
    image = QImage(10, 10, QImage.Format_ARGB32)
    painter = QPainter(image)
    try:
        return {text for _, _, text in axis.generateDrawSpecs(painter)[2]}
    finally:
        painter.end()


def test_long_value_names_are_all_written_on_the_axis(window, tmp_path):
    names = {0: "OFF", 2: "WAIT_INTERLOCK", 16: "FAULT_RUNNING", 32: "STOP"}
    values = np.array([0, 2, 16, 32], dtype=np.uint8)
    decoded = {"State": (np.arange(4.0), values, "", names), "Other": (np.arange(4.0), values, "V")}
    window.log_viewer.open_log(write_can_log(tmp_path / "names.mf4", [], decoded))
    for label in labels(window.log_viewer):
        check(window.log_viewer, label)
    QApplication.processEvents()
    other, state = window.log_viewer._plots
    assert axis_texts(state) == {f"{name} ({value})" for value, name in names.items()}
    # The same time must sit at the same place in every graph.
    assert other.getAxis("left").width() == state.getAxis("left").width()


def open_state(window, tmp_path, values: list[int], names: dict[int, str]):
    decoded = {"State": (np.arange(float(len(values))), np.array(values, np.uint8), "", names)}
    window.log_viewer.open_log(write_can_log(tmp_path / "state.mf4", [], decoded))
    check(window.log_viewer, labels(window.log_viewer)[0])
    QApplication.processEvents()
    (plot,) = window.log_viewer._plots
    return plot, plot.listDataItems()[0].getOriginalDataset()[1].tolist()


def test_states_are_spaced_evenly_and_a_value_without_a_name_shows_its_number(window, tmp_path):
    names = {0: "OFF", 1: "IDLE", 2: "READY", 16: "FAULT", 32: "UNUSED"}
    plot, positions = open_state(window, tmp_path, [0, 1, 2, 16, 5, 1], names)
    assert positions == [0, 1, 2, 4, 3, 1]
    assert axis_texts(plot) == {"OFF (0)", "IDLE (1)", "READY (2)", "5", "FAULT (16)"}


def test_a_number_with_one_named_value_keeps_its_scale(window, tmp_path):
    plot, positions = open_state(window, tmp_path, [0, 50, 100, 255], {255: "NOT_AVAILABLE"})
    assert positions == [0, 50, 100, 255]
    assert {"0", "100", "200"} <= axis_texts(plot)


def test_value_names_follow_the_factor_and_offset_of_their_signal():
    conversion = BaseConversion.factory(scale=0.5, offset=10, choices={0: "LOW", 4: "HIGH"})
    signal = Signal("Level", 0, 8, conversion=conversion)
    assert physical_value_names(signal) == {10: "LOW", 12: "HIGH"}
