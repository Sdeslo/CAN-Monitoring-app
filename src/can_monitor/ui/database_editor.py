from pathlib import Path
from typing import Any

from cantools.database.can import Message, Signal
from PySide6.QtCore import (
    QAbstractTableModel,
    QItemSelectionModel,
    QModelIndex,
    QPersistentModelIndex,
    QSortFilterProxyModel,
    Qt,
    QTimer,
)
from PySide6.QtCore import Signal as QtSignal
from PySide6.QtGui import QAction, QFocusEvent, QIcon, QKeySequence, QPalette, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFileDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QScrollArea,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from can_monitor.database.checks import Problem, find_problems
from can_monitor.database.document import Document
from can_monitor.database.fields import (
    COMMENT,
    MESSAGE_FIELDS,
    NO_SENDER,
    SIGNAL_FIELDS,
    VALUE_NAMES,
    Field,
    format_id,
)
from can_monitor.database.layout import multiplexer_values
from can_monitor.ui.bit_layout import BitLayout, signal_color
from can_monitor.ui.database_dialogs import NodesDialog, ValueTableDialog
from can_monitor.ui.tables import LinedTableView
from can_monitor.ui.theme import TOOLBAR_ICON_SIZE, set_icon, set_kind

type AnyIndex = QModelIndex | QPersistentModelIndex
type Item = Message | Signal
NO_PARENT = QModelIndex()
FILE_FILTER = "DBC databases (*.dbc);;All files (*)"


def warning_icon() -> QIcon:
    return QApplication.style().standardIcon(QStyle.SP_MessageBoxWarning)


class FieldTable(QAbstractTableModel):
    """Rows are messages or signals, columns their fields. Edits go through the document."""

    failed = QtSignal(str)
    edited = QtSignal()

    def __init__(self, document: Document, fields: tuple[Field, ...]) -> None:
        super().__init__()
        self.document = document
        self.fields = fields
        self.items: list = []
        self.problems: dict[int, list[str]] = {}

    def reload(self, items: list, problems: dict[int, list[str]]) -> None:
        self.problems = problems
        if len(items) != len(self.items) or any(
            a is not b for a, b in zip(items, self.items, strict=True)
        ):
            self.beginResetModel()
            self.items = list(items)
            self.endResetModel()
        elif items:
            last = self.index(len(items) - 1, self.columnCount() - 1)
            self.dataChanged.emit(self.index(0, 0), last)

    def rowCount(self, parent: AnyIndex = NO_PARENT) -> int:
        return 0 if parent.isValid() else len(self.items)

    def columnCount(self, parent: AnyIndex = NO_PARENT) -> int:
        return 0 if parent.isValid() else len(self.fields) + len(self.extra_headers())

    def extra_headers(self) -> tuple[str, ...]:
        """Read-only columns after the fields."""
        return ()

    def extra_text(self, item: Item, column: int) -> str:
        return ""

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):
        if orientation != Qt.Horizontal:
            return None
        if section >= len(self.fields):
            is_display = role == Qt.DisplayRole
            return self.extra_headers()[section - len(self.fields)] if is_display else None
        field = self.fields[section]
        if role == Qt.DisplayRole:
            return field.header
        if role == Qt.ToolTipRole and field.hint:
            return field.hint
        return None

    def flags(self, index: AnyIndex) -> Qt.ItemFlag:
        flags = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        if index.column() >= len(self.fields):
            return flags
        field = self.fields[index.column()]
        if field.is_flag:
            return flags | Qt.ItemIsUserCheckable
        if field.opens_dialog:
            return flags
        return flags | Qt.ItemIsEditable

    def data(self, index: AnyIndex, role: int = Qt.DisplayRole) -> Any:
        item = self.items[index.row()]
        if index.column() >= len(self.fields):
            column = index.column() - len(self.fields)
            return self.extra_text(item, column) if role == Qt.DisplayRole else None
        field = self.fields[index.column()]
        if field.is_flag:
            if role == Qt.CheckStateRole:
                return Qt.Checked if field.get(item) else Qt.Unchecked
            return None
        if role in (Qt.DisplayRole, Qt.EditRole):
            return format_id(item) if field.key == "frame_id" else field.format(field.get(item))
        if index.column() == 0:
            return self.name_decoration(index.row(), item, role)
        return None

    def setData(self, index: AnyIndex, value: Any, role: int = Qt.EditRole) -> bool:
        field = self.fields[index.column()]
        item = self.items[index.row()]
        try:
            if field.is_flag and role == Qt.CheckStateRole:
                self.document.set_value(item, field, Qt.CheckState(value) == Qt.Checked)
            elif role == Qt.EditRole:
                self.document.set_field(item, field, str(value))
            else:
                return False
        except ValueError as error:
            self.failed.emit(f"{field.header}: {error}")
            return False
        # Told once Qt is done with this edit: one change can affect every row and check.
        QTimer.singleShot(0, self.edited.emit)
        return True

    def choices(self, index: AnyIndex) -> tuple[str, ...]:
        """The values a drop-down offers in this cell, or none for typed text."""
        return self.fields[index.column()].choices if index.column() < len(self.fields) else ()

    def name_decoration(self, row: int, item: Item, role: int) -> Any:
        problems = self.problems.get(id(item))
        if problems and role == Qt.DecorationRole:
            return warning_icon()
        if problems and role == Qt.ToolTipRole:
            return "\n".join(problems)
        return None


class MessageTable(FieldTable):
    def __init__(self, document: Document) -> None:
        super().__init__(document, MESSAGE_FIELDS)

    def choices(self, index: AnyIndex) -> tuple[str, ...]:
        field = self.fields[index.column()] if index.column() < len(self.fields) else None
        if field is None or field.key != "senders":
            return super().choices(index)
        nodes = [node.name for node in self.document.database.nodes]
        current = field.format(field.get(self.items[index.row()]))
        # A message from another tool may have several senders: keep that choice offered.
        extra = [current] if current not in (NO_SENDER, *nodes) else []
        return (NO_SENDER, *nodes, *extra)


class SignalTable(FieldTable):
    def __init__(self, document: Document) -> None:
        super().__init__(document, SIGNAL_FIELDS)

    def choices(self, index: AnyIndex) -> tuple[str, ...]:
        field = self.fields[index.column()] if index.column() < len(self.fields) else None
        if field is None or field.key != "mode":
            return super().choices(index)
        message = self.document.message_of(self.items[index.row()])
        used = multiplexer_values(message)
        following = max(used) + 1 if used else 0
        return (*field.choices, *(f"m={value}" for value in [*used, following]))

    def name_decoration(self, row: int, item: Item, role: int) -> Any:
        decoration = super().name_decoration(row, item, role)
        if decoration is None and role == Qt.DecorationRole:
            # The same colour as in the bit layout.
            swatch = QPixmap(12, 12)
            swatch.fill(signal_color(row))
            return QIcon(swatch)
        return decoration


class ChoiceDelegate(QStyledItemDelegate):
    """A drop-down for fields with a fixed set of values; a text box for the others."""

    def __init__(self, model: FieldTable) -> None:
        super().__init__()
        self._model = model

    def _source(self, index: AnyIndex) -> QModelIndex:
        model = index.model()
        return model.mapToSource(index) if isinstance(model, QSortFilterProxyModel) else index

    def createEditor(self, parent: QWidget, option: QStyleOptionViewItem, index: AnyIndex):
        source = self._source(index)
        choices = self._model.choices(source)
        if not choices:
            editor = super().createEditor(parent, option, index)
        else:
            editor = QComboBox(parent)
            editor.addItems(choices)
            field = self._model.fields[source.column()]
            editor.setEditable(field.allows_typing)
            editor.activated.connect(lambda: self.commitData.emit(editor))
        # The Windows 11 style draws editors see-through, so the cell's own text showed
        # doubled under the editor's.
        for widget in (editor, getattr(editor, "lineEdit", lambda: None)()):
            if widget is not None:
                widget.setAutoFillBackground(True)
                widget.setBackgroundRole(QPalette.Base)
        return editor

    def setEditorData(self, editor: QWidget, index: AnyIndex) -> None:
        if isinstance(editor, QComboBox):
            editor.setCurrentText(index.data(Qt.EditRole))
        else:
            super().setEditorData(editor, index)

    def setModelData(self, editor: QWidget, model, index: AnyIndex) -> None:
        if isinstance(editor, QComboBox):
            model.setData(index, editor.currentText(), Qt.EditRole)
        else:
            super().setModelData(editor, model, index)


class CommitTextEdit(QPlainTextEdit):
    """Hands its text over when the user leaves it, for the item it was showing then."""

    committed = QtSignal(object, str)

    def __init__(self) -> None:
        super().__init__()
        self._item: Item | None = None
        self._shown = ""

    def show_item(self, item: Item | None, text: str) -> None:
        if self.hasFocus() and item is self._item:
            return  # Don't overwrite what is being typed.
        self._item, self._shown = item, text
        self.setPlainText(text)
        self.setEnabled(item is not None)

    def commit(self) -> None:
        if self._item is not None and self.toPlainText() != self._shown:
            self._shown = self.toPlainText()
            self.committed.emit(self._item, self._shown)

    def focusOutEvent(self, event: QFocusEvent) -> None:
        self.commit()
        super().focusOutEvent(event)


def make_table(model: QAbstractTableModel, widths: tuple[int, ...]) -> QTableView:
    view = LinedTableView()
    set_kind(view, "editor")
    view.setModel(model)
    view.setSelectionMode(QAbstractItemView.SingleSelection)
    view.setEditTriggers(
        QAbstractItemView.DoubleClicked
        | QAbstractItemView.EditKeyPressed
        | QAbstractItemView.AnyKeyPressed
    )
    for column, width in enumerate(widths):
        view.setColumnWidth(column, width)
    return view


def boxed(*widgets: QWidget) -> QWidget:
    box = QWidget()
    layout = QVBoxLayout(box)
    layout.setContentsMargins(0, 0, 0, 0)
    for widget in widgets:
        layout.addWidget(widget)
    return box


def splitter(orientation: Qt.Orientation, sizes: list[int], *widgets: QWidget) -> QSplitter:
    split = QSplitter(orientation)
    for widget in widgets:
        split.addWidget(widget)
    split.setSizes(sizes)
    return split


class DatabaseEditor(QWidget):
    title_changed = QtSignal(str)

    def __init__(self) -> None:
        super().__init__()
        self.document = Document()
        self._problems_by_item: dict[int, list[str]] = {}
        self._messages = MessageTable(self.document)
        self._signals = SignalTable(self.document)
        for model in (self._messages, self._signals):
            model.failed.connect(self._show_error)
            model.edited.connect(self._after_table_edit)

        self._message_filter = QSortFilterProxyModel()
        self._message_filter.setSourceModel(self._messages)
        self._message_filter.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self._message_filter.setFilterKeyColumn(-1)
        self._message_view = make_table(self._message_filter, (170, 80, 40, 40, 50, 90))
        self._message_view.setItemDelegate(ChoiceDelegate(self._messages))
        self._message_view.selectionModel().currentRowChanged.connect(self._message_selected)
        self._signal_view = make_table(
            self._signals, (160, 70, 50, 85, 80, 70, 70, 70, 70, 60, 110)
        )
        self._signal_view.setItemDelegate(ChoiceDelegate(self._signals))
        self._signal_view.selectionModel().currentRowChanged.connect(self._show_selection)
        self._signal_view.activated.connect(self._open_cell_dialog)

        self._bit_layout = BitLayout()
        self._bit_layout.signal_clicked.connect(self._select_signal)
        self._comment = CommitTextEdit()
        self._comment.committed.connect(lambda item, text: self._edit(item, COMMENT, text))
        self._problems = QListWidget()
        self._problems.itemClicked.connect(self._go_to_problem)
        self._problems.itemActivated.connect(self._go_to_problem)
        self._error = QLabel()
        set_kind(self._error, "error")
        self._error.setWordWrap(True)
        self._error.hide()
        self._message_title = QLabel()
        self._comment_title = QLabel()
        self._problems_title = QLabel()
        for title in (self._message_title, self._comment_title, self._problems_title):
            set_kind(title, "heading")

        self._build_actions()
        self._build_layout()
        self._reload()

    # Building

    def _build_actions(self) -> None:
        self._toolbar = QToolBar()
        self._toolbar.setIconSize(TOOLBAR_ICON_SIZE)

        def action(text: str, slot, shortcut=None, tip: str = "") -> QAction:
            item = QAction(text, self)
            item.triggered.connect(slot)
            tip = tip or text
            if shortcut:
                item.setShortcut(QKeySequence(shortcut))
                # Only while the Database tab is showing.
                item.setShortcutContext(Qt.WidgetWithChildrenShortcut)
                tip += f" ({item.shortcut().toString(QKeySequence.NativeText)})"
            item.setToolTip(tip)
            self.addAction(item)
            self._toolbar.addAction(item)
            return item

        new = action("New", self.new_database, QKeySequence.New, "New database")
        open_file = action("Open…", self.open_database, QKeySequence.Open, "Open a DBC file")
        self._save = action("Save", self.save, QKeySequence.Save)
        action("Save as…", self.save_as, QKeySequence.SaveAs)
        self._toolbar.addSeparator()
        self._undo = action("Undo", self._run_undo, QKeySequence.Undo)
        self._redo = action("Redo", self._run_redo, QKeySequence.Redo)
        self._toolbar.addSeparator()
        action(
            "Nodes…",
            self._edit_nodes,
            tip="Add, rename or delete the nodes that send and receive messages",
        )
        self._toolbar.addSeparator()
        action("Add message", self._add_message)
        self._delete_message = action("Delete message", self._remove_message)
        self._toolbar.addSeparator()
        self._add_signal = action("Add signal", self._add_new_signal)
        self._delete_signal = action("Delete signal", self._remove_signal)
        for item, icon, has_text in (
            (new, "new", True),
            (open_file, "open", True),
            (self._save, "save", True),
            (self._undo, "undo", False),
            (self._redo, "redo", False),
        ):
            set_icon(item, icon)
            if has_text:
                button = self._toolbar.widgetForAction(item)
                button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)

    def _build_layout(self) -> None:
        search = QLineEdit()
        search.setPlaceholderText("Find a message by name or ID")
        search.setClearButtonEnabled(True)
        search.textChanged.connect(self._message_filter.setFilterFixedString)
        left = boxed(
            search,
            splitter(
                Qt.Vertical,
                [500, 150],
                self._message_view,
                boxed(self._problems_title, self._problems),
            ),
        )

        texts = boxed(self._comment_title, self._comment)
        scroll = QScrollArea()
        scroll.setWidget(self._bit_layout)
        scroll.setMinimumWidth(self._bit_layout.sizeHint().width() + 24)
        right = splitter(
            Qt.Vertical,
            [350, 330],
            boxed(self._message_title, self._signal_view),
            splitter(Qt.Horizontal, [400, 460], texts, scroll),
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 10, 16, 16)
        layout.addWidget(self._toolbar)
        layout.addWidget(self._error)
        layout.addWidget(splitter(Qt.Horizontal, [450, 900], left, right), 1)

    # Files

    def confirm_discard(self) -> bool:
        """True when nothing is unsaved, or the user saved or dropped the changes."""
        self._commit_texts()
        if not self.document.is_modified:
            return True
        answer = QMessageBox.question(
            self,
            "Unsaved changes",
            f"Save the changes to {self._file_name()}?",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Save,
        )
        if answer == QMessageBox.Save:
            return self.save()
        return answer == QMessageBox.Discard

    def new_database(self) -> None:
        if self.confirm_discard():
            self._set_document(Document())

    def open_database(self) -> None:
        if not self.confirm_discard():
            return
        name, _ = QFileDialog.getOpenFileName(self, "Open a database", self._folder(), FILE_FILTER)
        if name:
            self.open_path(Path(name))

    def open_path(self, path: Path) -> None:
        try:
            self._set_document(Document.open(path))
        except ValueError as error:
            self._show_error(str(error))

    def save(self) -> bool:
        if self.document.path is None:
            return self.save_as()
        return self._save_to(None)

    def save_as(self) -> bool:
        name, _ = QFileDialog.getSaveFileName(
            self, "Save the database", self._folder(), FILE_FILTER
        )
        return bool(name) and self._save_to(Path(name))

    def _save_to(self, path: Path | None) -> bool:
        self._commit_texts()
        try:
            self.document.save(path)
        except ValueError as error:
            self._show_error(str(error))
            return False
        self._show_error("")
        self._update_title()
        return True

    def _folder(self) -> str:
        return str(self.document.path.parent) if self.document.path else ""

    def _file_name(self) -> str:
        return self.document.path.name if self.document.path else "the new database"

    def _set_document(self, document: Document) -> None:
        self.document = document
        self._messages.document = self._signals.document = document
        self._show_error("")
        self._message_view.setCurrentIndex(QModelIndex())
        self._reload()
        if document.database.messages:
            self._select(document.database.messages[0], None)

    # Edits

    def _edit(self, item: Item, field: Field, text: str) -> None:
        try:
            self.document.set_field(item, field, text)
            self._show_error("")
        except ValueError as error:
            self._show_error(f"{field.header}: {error}")
        self._reload()

    def _after_table_edit(self) -> None:
        self._show_error("")
        self._reload()

    def _run_undo(self) -> None:
        self._commit_texts()
        self.document.undo()
        self._reload()

    def _run_redo(self) -> None:
        self.document.redo()
        self._reload()

    def _add_message(self) -> None:
        message = self.document.add_message()
        self._reload()
        self._select(message, None)
        self._message_view.edit(self._message_view.currentIndex())

    def _remove_message(self) -> None:
        message = self._current_message()
        if message:
            self.document.delete_message(message)
            self._reload()

    def _add_new_signal(self) -> None:
        message = self._current_message()
        if message:
            signal = self.document.add_signal(message)
            self._reload()
            self._select(message, signal)
            self._signal_view.edit(self._signal_view.currentIndex())

    def _open_cell_dialog(self, index: QModelIndex) -> None:
        if index.column() < len(SIGNAL_FIELDS) and SIGNAL_FIELDS[index.column()].opens_dialog:
            self._edit_values(self._signals.items[index.row()])

    def _edit_values(self, signal: Signal) -> None:
        dialog = ValueTableDialog(self, signal.name, VALUE_NAMES.get(signal))
        if dialog.exec():
            self.document.set_value(signal, VALUE_NAMES, dialog.names)
            self._reload()

    def _edit_nodes(self) -> None:
        dialog = NodesDialog(
            self, self.document.database.nodes, self.document.node_users, self.document.edit_nodes
        )
        if dialog.exec():
            self._reload()

    def _remove_signal(self) -> None:
        message, signal = self._current_message(), self._current_signal()
        if message and signal:
            try:
                self.document.delete_signal(message, signal)
            except ValueError as error:
                self._show_error(str(error))
            self._reload()

    def _commit_texts(self) -> None:
        """Takes in a comment still being typed."""
        self._comment.commit()

    def _show_error(self, text: str) -> None:
        self._error.setText(text)
        self._error.setVisible(bool(text))

    # Showing

    def _reload(self) -> None:
        """Shows the document again after any change, keeping the selection."""
        message, signal = self._current_message(), self._current_signal()
        database = self.document.database
        problems = find_problems(database)
        self._problems_by_item = {}
        for problem in problems:
            key = id(problem.signal or problem.message)
            self._problems_by_item.setdefault(key, []).append(problem.text)
        self._messages.reload(database.messages, self._problems_by_item)
        if message not in database.messages:
            message = signal = None
        self._signals.reload(message.signals if message else [], self._problems_by_item)
        if message is None or signal not in message.signals:
            signal = None
        self._select(message, signal)
        self._show_problems(problems)
        self._update_title()

    def _show_problems(self, problems: list[Problem]) -> None:
        self._problems.clear()
        count = len(problems)
        self._problems_title.setText(
            f"Checks: {count} warning{'s' * (count != 1)}" if count else "Checks: no warnings"
        )
        for problem in problems:
            where = problem.message.name + (f" › {problem.signal.name}" if problem.signal else "")
            item = QListWidgetItem(warning_icon(), f"{where}: {problem.text}")
            item.setData(Qt.UserRole, problem)
            self._problems.addItem(item)

    def _go_to_problem(self, item: QListWidgetItem) -> None:
        problem: Problem = item.data(Qt.UserRole)
        self._select(problem.message, problem.signal)

    def _update_title(self) -> None:
        document = self.document
        self._save.setEnabled(document.is_modified or document.path is None)
        self._undo.setEnabled(document.undo_text is not None)
        self._redo.setEnabled(document.redo_text is not None)
        self._undo.setText(f"Undo: {document.undo_text}" if document.undo_text else "Undo")
        self._redo.setText(f"Redo: {document.redo_text}" if document.redo_text else "Redo")
        name = document.path.name if document.path else "New database"
        self.title_changed.emit(f"{name}{' *' if document.is_modified else ''}")

    def _current_message(self) -> Message | None:
        index = self._message_filter.mapToSource(self._message_view.currentIndex())
        return self._messages.items[index.row()] if index.isValid() else None

    def _current_signal(self) -> Signal | None:
        index = self._signal_view.currentIndex()
        return self._signals.items[index.row()] if index.isValid() else None

    def _select(self, message: Message | None, signal: Signal | None) -> None:
        if message is not None and message is not self._current_message():
            source = self._messages.index(self._messages.items.index(message), 0)
            if not self._message_filter.mapFromSource(source).isValid():
                self._message_filter.setFilterFixedString("")  # The search hid it.
            self._message_view.setCurrentIndex(self._message_filter.mapFromSource(source))
        if signal is not None and signal is not self._current_signal():
            self._signal_view.selectionModel().setCurrentIndex(
                self._signals.index(self._signals.items.index(signal), 0),
                QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows,
            )
        self._show_selection()

    def _select_signal(self, signal: Signal) -> None:
        self._select(self._current_message(), signal)

    def _message_selected(self, *_) -> None:
        message = self._current_message()
        self._signals.reload(message.signals if message else [], self._problems_by_item)
        self._show_selection()

    def _show_selection(self, *_) -> None:
        message, signal = self._current_message(), self._current_signal()
        if message:
            kind = "extended" if message.is_extended_frame else "standard"
            kind += " CAN FD" if message.is_fd else ""
            count = len(message.signals)
            self._message_title.setText(
                f"<b>{message.name}</b>: ID {format_id(message)} ({kind}), "
                f"{message.length} bytes, {count} signal{'s' * (count != 1)}"
            )
        else:
            self._message_title.setText("Select a message to see its signals.")
        target = signal or message
        self._comment_title.setText(f"Comment of {target.name}" if target else "Comment")
        self._comment.show_item(target, COMMENT.get(target) if target else "")
        self._bit_layout.show_message(message, signal)
        self._delete_message.setEnabled(message is not None)
        self._add_signal.setEnabled(message is not None)
        self._delete_signal.setEnabled(signal is not None)
