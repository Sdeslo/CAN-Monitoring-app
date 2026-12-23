import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from can_monitor.core.frame import Frame
from can_monitor.core.traffic import Traffic
from can_monitor.database.document import Document
from can_monitor.database.live import LiveDecoder
from can_monitor.ui.tables import IdTable

SAMPLE = Path(__file__).parent / "data" / "sample.dbc"
ENGINE = Frame(0.0, 0x100, bytes([0x10, 0x27, 130, 3, 0, 0, 0, 0]), 8)
UNKNOWN = Frame(0.0, 0x7FF, bytes(8), 8)


def multiplexed(selector: int, value: int) -> Frame:
    return Frame(0.0, 0x18FE_F0E5, bytes([selector, value, 0]), 3, is_extended=True)


@pytest.fixture
def table():
    _ = QApplication.instance() or QApplication([])
    table = IdTable({})
    table.set_decoder(LiveDecoder(Document.open(SAMPLE)))
    return table


def show(table: IdTable, *frames: Frame) -> None:
    traffic = Traffic()
    traffic.add(list(frames))
    table.note(frames)
    table.set_rows(traffic.summaries())


def signals(table: IdTable) -> list[str]:
    """What each line shows of its signals: the name of an expanded one is under Data."""
    data, signals = table.HEADERS.index("Data"), table.HEADERS.index("Signals")
    texts = []
    for row in range(table.rowCount()):
        text = table.data(table.index(row, signals))
        if table.is_signal(table.index(row, 0)):
            text = f"{table.data(table.index(row, data))} {text}"
        texts.append(" ".join(text.split()))
    return texts


def test_a_line_expands_into_one_row_per_signal_and_closes_again(table):
    show(table, ENGINE, UNKNOWN)
    closed = signals(table)
    table.toggle(table.index(0, 0))
    assert signals(table) == [
        "",
        "EngineSpeed 2500.00 rpm",
        "CoolantTemp 90 degC",
        "Gear Drive",
        "Power 0 W",
        "",
    ]
    table.toggle(table.index(1, 0))  # A signal row: nothing to open.
    assert table.rowCount() == 6
    table.toggle(table.index(0, 0))
    assert signals(table) == closed


def test_a_line_without_signals_does_not_expand(table):
    show(table, UNKNOWN)
    table.toggle(table.index(0, 0))
    assert table.rowCount() == 1


def test_a_multiplexed_signal_keeps_its_last_value_even_from_a_frame_never_shown(table):
    show(table, multiplexed(0, 0))
    table.toggle(table.index(0, 0))
    assert signals(table)[1:] == ["Mux 0", "ValueA 0.0 V", "ValueB –"]
    show(table, multiplexed(1, 200), multiplexed(0, 50))
    assert signals(table)[1:] == ["Mux 0", "ValueA 5.0 V", "ValueB 2.00 A"]


def test_an_expanded_line_survives_the_database_losing_its_message(table):
    show(table, ENGINE)
    table.toggle(table.index(0, 0))
    table.set_decoder(LiveDecoder(Document()))
    assert table.rowCount() == 1
