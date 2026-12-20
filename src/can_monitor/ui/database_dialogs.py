from collections.abc import Callable

from cantools.database.can import Node
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from can_monitor.database.fields import value_names_from_rows

# Kept with the row so a renamed node stays the same node, with its comment and attributes.
NODE_ROLE = Qt.UserRole


class TableDialog(QDialog):
    """A table with + and − buttons above it, an error line and OK / Cancel."""

    def __init__(self, parent: QWidget, title: str, heading: str, headers: list[str]) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(420, 380)
        self.table = QTableWidget(0, len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(
            QAbstractItemView.DoubleClicked
            | QAbstractItemView.EditKeyPressed
            | QAbstractItemView.AnyKeyPressed
        )
        self.error = QLabel()
        self.error.setStyleSheet("color: #e05050")
        self.error.setWordWrap(True)

        title_label = QLabel(heading)
        bold = QFont(title_label.font())
        bold.setBold(True)
        title_label.setFont(bold)
        top = QHBoxLayout()
        top.addWidget(title_label, 1)
        for text, tip, slot in (
            ("+", "Add a row", self.add_row),
            ("−", "Delete the selected rows", self.delete_rows),
        ):
            button = QToolButton(text=text)
            button.setToolTip(tip)
            big = QFont(button.font())
            big.setPointSizeF(big.pointSizeF() * 1.4)
            big.setBold(True)
            button.setFont(big)
            button.setFixedSize(34, 30)
            button.clicked.connect(slot)
            top.addWidget(button)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.try_accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.error)
        layout.addWidget(buttons)

    def append_row(self, texts: list[str]) -> int:
        row = self.table.rowCount()
        self.table.insertRow(row)
        for column, text in enumerate(texts):
            self.table.setItem(row, column, QTableWidgetItem(text))
        return row

    def add_row(self) -> None:
        row = self.append_row([""] * self.table.columnCount())
        self.table.setCurrentCell(row, 0)
        self.table.editItem(self.table.item(row, 0))

    def delete_rows(self) -> None:
        for row in sorted({index.row() for index in self.table.selectedIndexes()}, reverse=True):
            self.table.removeRow(row)

    def texts(self) -> list[list[str]]:
        return [
            [
                (self.table.item(row, c) or QTableWidgetItem()).text()
                for c in range(self.table.columnCount())
            ]
            for row in range(self.table.rowCount())
        ]

    def try_accept(self) -> None:
        raise NotImplementedError


class ValueTableDialog(TableDialog):
    """Names for a signal's raw values, as in Vector's value tables."""

    def __init__(self, parent: QWidget, signal_name: str, names: dict[int, str]) -> None:
        super().__init__(
            parent, f"Values of {signal_name}", "Signal values", ["Description", "Value"]
        )
        for value, name in sorted(names.items()):
            row = self.append_row([name, str(value)])
            self.table.item(row, 1).setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.names = dict(names)

    def try_accept(self) -> None:
        self.table.setCurrentItem(None)  # Ends an edit still open in a cell.
        try:
            self.names = value_names_from_rows([(a, b) for a, b in self.texts()])
        except ValueError as error:
            self.error.setText(str(error))
            return
        self.accept()


class NodesDialog(TableDialog):
    """The database's nodes (BU_), which messages send and signals receive."""

    def __init__(
        self,
        parent: QWidget,
        nodes: list[Node],
        users: Callable[[str], int],
        apply: Callable[[list[tuple[Node | None, str]]], None],
    ) -> None:
        super().__init__(parent, "Nodes", "Nodes", ["Name", "Used by"])
        self._users = users
        self._apply = apply
        for node in nodes:
            row = self.append_row([node.name, str(users(node.name))])
            self.table.item(row, 0).setData(NODE_ROLE, node)
            used = self.table.item(row, 1)
            used.setFlags(used.flags() & ~Qt.ItemIsEditable)
            used.setToolTip("Messages that send it and signals that receive it")

    def add_row(self) -> None:
        super().add_row()
        used = self.table.item(self.table.rowCount() - 1, 1)
        used.setText("0")
        used.setFlags(used.flags() & ~Qt.ItemIsEditable)

    def delete_rows(self) -> None:
        rows = sorted({index.row() for index in self.table.selectedIndexes()})
        used = [
            self.table.item(row, 0).text()
            for row in rows
            if int(self.table.item(row, 1).text() or 0) > 0
        ]
        if used:
            answer = QMessageBox.question(
                self,
                "Delete used nodes",
                f"{', '.join(used)} still send or receive signals. Delete and remove "
                "them from every message and signal?",
            )
            if answer != QMessageBox.Yes:
                return
        super().delete_rows()

    def try_accept(self) -> None:
        self.table.setCurrentItem(None)
        rows = [
            (self.table.item(row, 0).data(NODE_ROLE), self.table.item(row, 0).text())
            for row in range(self.table.rowCount())
        ]
        try:
            self._apply(rows)
        except ValueError as error:
            self.error.setText(str(error))
            return
        self.accept()
