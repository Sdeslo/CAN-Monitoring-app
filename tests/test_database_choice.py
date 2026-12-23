import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QFileDialog

from can_monitor.database.document import Document
from can_monitor.ui.database_choice import EDITOR, FILE, OTHER, DatabaseChoice

SAMPLE = Path(__file__).parent / "data" / "sample.dbc"


@pytest.fixture
def editor_document():
    return Document()


@pytest.fixture
def choice(editor_document):
    _ = QApplication.instance() or QApplication([])
    return DatabaseChoice(lambda: editor_document)


def pick(choice: DatabaseChoice, index: int) -> None:
    choice.setCurrentIndex(index)
    choice.activated.emit(index)


def test_a_file_replaces_the_editors_database_until_the_editor_is_picked_again(
    choice, editor_document, monkeypatch
):
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(SAMPLE), ""))
    pick(choice, OTHER)
    assert choice.document.path == SAMPLE and choice.currentText() == "sample.dbc"
    pick(choice, EDITOR)
    assert choice.document is editor_document
    pick(choice, FILE)
    assert choice.document.path == SAMPLE


def test_cancelling_or_failing_keeps_the_previous_choice(
    choice, editor_document, monkeypatch, tmp_path
):
    choice.open_file(SAMPLE)
    pick(choice, EDITOR)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: ("", ""))
    pick(choice, OTHER)
    assert choice.document is editor_document and choice.currentIndex() == EDITOR
    broken = tmp_path / "broken.dbc"
    broken.write_text("not a database")
    errors = []
    choice.failed.connect(errors.append)
    choice.open_file(broken)
    assert errors and choice.document is editor_document and choice.currentIndex() == EDITOR
