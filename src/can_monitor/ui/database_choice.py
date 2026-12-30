from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QComboBox, QFileDialog, QWidget

from can_monitor.database.document import Document

EDITOR, OTHER, FILE = range(3)
MAX_WIDTH_PX = 260


class DatabaseChoice(QComboBox):
    """Picks what a tab decodes with: the database editor's database, unsaved edits included, or a
    DBC file of the tab's own."""

    changed = Signal()
    failed = Signal(str)

    def __init__(self, editor_document: Callable[[], Document]) -> None:
        super().__init__()
        self._editor_document = editor_document
        self._file: Document | None = None
        self._chosen = EDITOR
        self.addItems(["", "Other DBC file…"])
        self.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.setMaximumWidth(MAX_WIDTH_PX)
        self.setToolTip("The DBC file that gives message names and signal values")
        self.show_editor_name()
        self.activated.connect(self._activated)

    @property
    def document(self) -> Document:
        return self._file if self._chosen == FILE else self._editor_document()

    def show_editor_name(self) -> None:
        path = self._editor_document().path
        self.setItemText(EDITOR, f"Database editor ({path.name})" if path else "Database editor")

    def use_file(self, path: Path) -> None:
        """The editor's database if it is this file, to follow its edits."""
        editor_path = self._editor_document().path
        if editor_path and editor_path.resolve() == path.resolve():
            self._choose(EDITOR)
        else:
            self.open_file(path)

    def open_file(self, path: Path) -> None:
        try:
            document = Document.open(path)
        except ValueError as error:
            self.setCurrentIndex(self._chosen)
            self.failed.emit(str(error))
            return
        self._file = document
        if self.count() == FILE:
            self.addItem("")
        self.setItemText(FILE, path.name)
        self.setItemData(FILE, str(path), Qt.ToolTipRole)
        self._choose(FILE)

    def _activated(self, index: int) -> None:
        if index != OTHER:
            self._choose(index)
            return
        self.setCurrentIndex(self._chosen)
        parent: QWidget = self.window()
        path, _ = QFileDialog.getOpenFileName(parent, "Decode with", "", "DBC files (*.dbc)")
        if path:
            self.open_file(Path(path))

    def _choose(self, index: int) -> None:
        self._chosen = index
        self.setCurrentIndex(index)
        self.changed.emit()
