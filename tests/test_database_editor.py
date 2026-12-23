import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from can_monitor.ui.main_window import MainWindow

SAMPLE = Path(__file__).parent / "data" / "sample.dbc"


@pytest.fixture
def editor(tmp_path: Path):
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    path = tmp_path / "sample.dbc"
    path.write_bytes(SAMPLE.read_bytes())
    window.database_editor.open_path(path)
    yield window.database_editor
    window.database_editor.document._saved_at = len(window.database_editor.document._undo)
    window.close()
    app.processEvents()


def cell(model, row: int, header: str):
    column = [model.headerData(c, Qt.Horizontal) for c in range(model.columnCount())].index(header)
    return model.index(row, column)


def test_editing_a_cell_changes_the_database_and_undo_restores_it(editor):
    model = editor._signals
    assert editor._current_message().name == "EngineData"
    assert model.setData(cell(model, 0, "Name"), "Speed")
    QApplication.processEvents()
    assert editor.document.database.messages[0].signals[0].name == "Speed"
    assert editor.window().page_buttons.button(1).text() == "Database editor *"
    editor._undo.trigger()
    assert model.data(cell(model, 0, "Name")) == "EngineSpeed"


def test_an_invalid_value_is_refused_with_a_reason_and_nothing_changes(editor):
    model = editor._messages
    assert not model.setData(cell(model, 0, "Bytes"), "9")
    assert "Bytes" in editor._error.text()
    assert not editor.document.is_modified


def test_an_overlap_shows_as_a_warning_that_leads_to_the_signal(editor):
    model = editor._signals
    model.setData(cell(model, 1, "Start bit"), "4")
    QApplication.processEvents()
    assert editor._problems.count() > 0
    editor._go_to_problem(editor._problems.item(0))
    assert editor._current_signal().name in ("EngineSpeed", "CoolantTemp")


def test_a_comment_typed_in_the_box_is_kept_when_saving(editor):
    editor._comment.setPlainText("Typed but not yet left.")
    assert editor.save()
    assert "Typed but not yet left." in editor.document.path.read_text("cp1252")


def test_the_value_table_dialog_stores_its_rows_and_refuses_a_repeated_value(editor):
    from can_monitor.ui.database_dialogs import ValueTableDialog

    dialog = ValueTableDialog(editor, "Gear", {0: "Park"})
    dialog.append_row(["Drive", "3"])
    dialog.try_accept()
    assert dialog.names == {0: "Park", 3: "Drive"}
    dialog.append_row(["Again", "3"])
    dialog.try_accept()
    assert "already" in dialog.error.text()


def test_the_sender_drop_down_offers_the_nodes(editor):
    model = editor._messages
    assert model.choices(cell(model, 0, "Sender")) == ("(none)", "ECU", "Display", "Logger")
    assert model.setData(cell(model, 0, "Sender"), "Display")
    QApplication.processEvents()
    assert editor.document.database.messages[0].senders == ["Display"]
    assert model.setData(cell(model, 0, "Sender"), "(none)")
    assert editor.document.database.messages[0].senders == []


def test_the_mode_drop_down_offers_the_values_in_use_and_the_next_one(editor):
    message = editor.document.database.get_message_by_name("J1939Like")
    editor._select(message, None)
    model = editor._signals
    assert model.choices(cell(model, 2, "Mode")) == ("Signal", "Multiplexer", "m=0", "m=1", "m=2")
    assert model.setData(cell(model, 2, "Mode"), "m=2")
    QApplication.processEvents()
    assert model.data(cell(model, 2, "Mode")) == "m=2"


def test_a_mode_not_in_the_list_can_be_typed(editor):
    from PySide6.QtWidgets import QComboBox

    message = editor.document.database.get_message_by_name("J1939Like")
    editor._select(message, None)
    view, index = editor._signal_view, cell(editor._signals, 2, "Mode")
    view.edit(index)
    combo = view.findChild(QComboBox)
    assert combo.isEditable()
    combo.setEditText("m=5")
    editor._signal_view.itemDelegate().setModelData(combo, editor._signals, index)
    QApplication.processEvents()
    assert editor._signals.data(index) == "m=5"
