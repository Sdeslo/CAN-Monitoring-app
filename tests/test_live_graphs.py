import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from can_monitor.core.frame import Frame
from can_monitor.core.history import HISTORY_S, TRIM_STEP_S, History
from can_monitor.database.document import Document
from can_monitor.database.fields import SIGNAL_FIELDS
from can_monitor.database.live import LiveDecoder, SignalKey
from can_monitor.ui.live_graphs import LiveGraphs

SAMPLE = Path(__file__).parent / "data" / "sample.dbc"
SPEED = SignalKey(0x100, False, "EngineSpeed")
GEAR = SignalKey(0x100, False, "Gear")
VALUE_B = SignalKey(0x18FE_F0E5, True, "ValueB")


def engine(time_s: float, speed_raw: int = 0, gear: int = 0) -> Frame:
    data = speed_raw.to_bytes(2, "little") + bytes([0, gear, 0, 0, 0, 0])
    return Frame(time_s, 0x100, data, 8)


@pytest.fixture
def document():
    return Document.open(SAMPLE)


@pytest.fixture
def graphs(document):
    app = QApplication.instance() or QApplication([])
    graphs = LiveGraphs()
    graphs.set_decoder(LiveDecoder(document), [])
    graphs.show()
    yield graphs
    graphs.close()
    app.processEvents()


def curve(graphs: LiveGraphs, index: int = 0) -> list[tuple[float, float]]:
    times, values = graphs._graphs[index].curve.getOriginalDataset()
    return [] if times is None else list(zip(times.tolist(), values.tolist(), strict=True))


def test_a_new_graph_starts_with_the_recent_frames_and_follows_the_next_ones(graphs):
    graphs.toggle(SPEED, [engine(1, 4000), Frame(1.5, 0x7FF, b"", 0)])
    graphs.record([engine(2, 8000)])
    graphs.refresh(is_live=True)
    assert curve(graphs) == [(1, 1000), (2, 2000)]
    graphs.toggle(SPEED, [])
    assert graphs._graphs == [] and graphs.colors == {}


def test_a_paused_graph_stays_still_and_has_no_hole_afterwards(graphs):
    graphs.toggle(SPEED, [engine(1)])
    graphs.record([engine(2)])
    graphs.refresh(is_live=True)
    graphs.refresh(is_live=False)
    graphs.record([engine(3)])
    graphs.refresh(is_live=False)
    assert [time_s for time_s, _ in curve(graphs)] == [1, 2]
    graphs.record([engine(4)])
    graphs.refresh(is_live=True)
    assert [time_s for time_s, _ in curve(graphs)] == [1, 2, 3, 4]


def test_rescale_brings_a_zoomed_graph_back_to_its_signal(graphs):
    graphs.toggle(SPEED, [engine(1, 4000), engine(2, 8000)])
    graphs.refresh(is_live=True)
    assert not graphs.can_rescale
    graphs.refresh(is_live=False)
    plot = graphs._graphs[0].plot
    QApplication.processEvents()
    fitted = plot.viewRange()
    plot.setXRange(1.4, 1.5)
    plot.setYRange(50_000, 60_000)
    QApplication.processEvents()
    assert graphs.can_rescale
    graphs.rescale()
    QApplication.processEvents()
    assert plot.viewRange() == [pytest.approx(axis) for axis in fitted]
    assert plot.viewRange()[1][0] <= 1000 and plot.viewRange()[1][1] >= 2000


def test_one_graph_holds_every_signal_and_splits_again(graphs):
    recent = [engine(1, 4000, gear=1), engine(2, 8000, gear=1)]
    graphs.set_layout("One graph")
    graphs.toggle(SPEED, recent)
    graphs.toggle(GEAR, recent)
    graphs.record([engine(3, 4000, gear=2)])
    graphs.refresh(is_live=True)
    plots = {id(graph.plot) for graph in graphs._graphs}
    assert len(plots) == 1
    assert curve(graphs, 0) == [(1, 1000), (2, 2000), (3, 1000)]
    # Its number, not its place among the states.
    assert curve(graphs, 1) == [(1, 1), (2, 1), (3, 2)]
    assert graphs._legend.isVisible()
    assert all(graph.title in graphs._legend.text() for graph in graphs._graphs)

    graphs.set_layout("One graph per signal")
    assert not graphs._legend.isVisible()
    assert len({id(graph.plot) for graph in graphs._graphs}) == 2
    assert curve(graphs, 1) == [(1, 0), (2, 0), (3, 1)]


def test_a_paused_zoom_survives_a_change_of_layout(graphs):
    graphs.toggle(SPEED, [engine(1), engine(9)])
    graphs.toggle(GEAR, [engine(1), engine(9)])
    graphs.refresh(is_live=True)
    graphs.refresh(is_live=False)
    graphs._graphs[0].plot.setXRange(2, 4, padding=0)
    graphs.set_layout("One graph")
    assert graphs._graphs[0].plot.viewRange()[0] == pytest.approx([2, 4])
    graphs.rescale()
    assert graphs._graphs[0].plot.viewRange()[0] == pytest.approx([0, 30])


def test_a_multiplexed_signal_only_has_points_from_the_frames_that_carry_it(graphs):
    def frame(time_s, selector):
        return Frame(time_s, 0x18FE_F0E5, bytes([selector, 100, 0]), 3, is_extended=True)

    graphs.toggle(VALUE_B, [frame(1, 1), frame(2, 0), frame(3, 1)])
    assert curve(graphs) == [(1, 1.0), (3, 1.0)]


def test_a_state_that_appears_gets_its_own_line(graphs, document):
    names = document.database.messages[0].get_signal_by_name("Gear").choices
    low, high = sorted(int(value) for value in names)[:2]
    graphs.toggle(GEAR, [engine(1, gear=high)])
    graphs.refresh(is_live=True)
    assert curve(graphs) == [(1, 0)]
    graphs.record([engine(2, gear=low)])
    graphs.refresh(is_live=True)
    assert curve(graphs) == [(1, 1), (2, 0)]


def test_editing_a_signal_recomputes_its_graph_and_removing_it_removes_the_graph(graphs, document):
    recent = [engine(1, 4000)]
    graphs.toggle(SPEED, recent)
    signal = document.database.messages[0].get_signal_by_name("EngineSpeed")
    scale = next(field for field in SIGNAL_FIELDS if field.key == "scale")
    document.set_field(signal, scale, "1")
    graphs.set_decoder(LiveDecoder(document), recent)
    assert curve(graphs) == [(1, 4000)]
    graphs.set_decoder(LiveDecoder(Document()), recent)
    assert graphs._graphs == []


def test_history_keeps_only_the_last_minutes():
    history = History()
    end_s = HISTORY_S + 2 * TRIM_STEP_S
    for time_s in range(end_s + 1):
        history.add(time_s, time_s)
    times, values = history.since(float("-inf"))
    assert HISTORY_S <= len(history) <= HISTORY_S + TRIM_STEP_S + 1
    assert times[-1] == values[-1] == end_s
    # One before, so that the line reaches the edge of the graph.
    assert history.since(end_s - 1)[0].tolist() == [end_s - 2, end_s - 1, end_s]
