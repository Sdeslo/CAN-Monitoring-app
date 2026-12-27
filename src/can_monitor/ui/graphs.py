"""What the Log viewer's graphs and the Monitor's live graphs have in common."""

from collections.abc import Iterable

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt
from PySide6.QtGui import QFontMetrics

ONE_GRAPH = "One graph"
GRAPH_EACH = "One graph per signal"
GRAPH_HEIGHT_PX = 140
# Around the plot itself: the title, the time axis and the margins.
GRAPH_FRAME_HEIGHT_PX = 60
STATE_HEIGHT_PX = 20
LEFT_AXIS_WIDTH_PX = 110
MAX_VALUE_NAME_WIDTH_PX = 260
# Beside the text: the unit, the tick and its spacing.
LEFT_AXIS_MARGIN_PX = 34
# A log's own conversion and the database's may differ in the last digit.
VALUE_DIGITS = 9


def add_plot(graphs: pg.GraphicsLayoutWidget, row: int, linked_to: pg.PlotItem | None):
    plot = graphs.addPlot(row=row, col=0)
    plot.showGrid(x=True, y=True, alpha=0.2)
    plot.setDownsampling(auto=True, mode="peak")
    plot.setClipToView(True)
    plot.getAxis("left").setWidth(LEFT_AXIS_WIDTH_PX)
    if linked_to:
        plot.setXLink(linked_to)
    return plot


def fit_values(plot: pg.PlotItem) -> None:
    """Fits the value axis to what is in view, and keeps it so until the next zoom."""
    plot.enableAutoRange(axis="y")
    plot.setAutoVisible(y=True)


def find_states(present: Iterable[float], value_names: dict[float, str]) -> list[float]:
    """The values a signal takes, to be spaced evenly whatever their numbers. Empty for a signal
    that is a number, even when a few of its values have a name (255 for "not available")."""
    present = sorted({round(value, VALUE_DIGITS) for value in present})
    names = {round(value, VALUE_DIGITS) for value in value_names}
    unnamed = sum(value not in names for value in present)
    return present if unnamed <= len(names) and unnamed < len(present) else []


def state_positions(values: np.ndarray, states: list[float]) -> np.ndarray:
    return np.searchsorted(states, np.round(values, VALUE_DIGITS))


def name_states(
    plot: pg.PlotItem, states: list[float], value_names: dict[float, str], metrics: QFontMetrics
) -> int:
    """Writes the names on the left axis, and returns the width it needs: pyqtgraph leaves out a
    label that is wider than the axis."""
    names = {round(value, VALUE_DIGITS): name for value, name in value_names.items()}
    texts = []
    for value in states:
        if value not in names:
            texts.append(f"{value:.9g}")
            continue
        number = f" ({value:.9g})"
        room = MAX_VALUE_NAME_WIDTH_PX - metrics.horizontalAdvance(number)
        texts.append(metrics.elidedText(names[value], Qt.ElideRight, room) + number)
    plot.getAxis("left").setTicks([list(enumerate(texts))])
    widest = max(metrics.horizontalAdvance(text) for text in texts)
    return max(LEFT_AXIS_WIDTH_PX, widest + LEFT_AXIS_MARGIN_PX)


def graph_height(states: list[float]) -> int:
    return max(GRAPH_HEIGHT_PX, GRAPH_FRAME_HEIGHT_PX + STATE_HEIGHT_PX * len(states))


def label_unit(plot: pg.PlotItem, unit: str) -> None:
    # As text, not pyqtgraph's units=, which would rescale values to SI prefixes (krpm).
    plot.setLabel("left", unit)


def with_unit(label: str, unit: str) -> str:
    return f"{label} [{unit}]" if unit else label
