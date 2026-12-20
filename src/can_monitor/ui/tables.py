from collections import deque
from collections.abc import Sequence

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QPersistentModelIndex, Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QAbstractItemView, QTableView

from can_monitor.core.frame import Frame
from can_monitor.core.traffic import TRACE_MAX_FRAMES, IdSummary

type AnyIndex = QModelIndex | QPersistentModelIndex
NO_PARENT = QModelIndex()


def format_id(frame: Frame) -> str:
    return f"{frame.can_id:08X}" if frame.is_extended else f"{frame.can_id:03X}"


def format_kind(frame: Frame) -> str:
    parts = ["Ext" if frame.is_extended else "Std"]
    if frame.is_remote:
        parts.append("remote")
    if frame.is_fd:
        parts.append("FD+BRS" if frame.has_bit_rate_switch else "FD")
    return " ".join(parts)


class FrameTable(QAbstractTableModel):
    """Rows are replaced all at once: Qt only asks for the visible ones."""

    HEADERS: tuple[str, ...] = ()

    def __init__(self) -> None:
        super().__init__()
        self._rows: Sequence = ()
        # Kept apart from len(self._rows): the trace changes its rows in place.
        self._row_count = 0

    def set_rows(self, rows: Sequence) -> None:
        old_count, new_count = self._row_count, len(rows)
        if new_count > old_count:
            self.beginInsertRows(NO_PARENT, old_count, new_count - 1)
        elif new_count < old_count:
            self.beginRemoveRows(NO_PARENT, new_count, old_count - 1)
        self._rows, self._row_count = rows, new_count
        if new_count > old_count:
            self.endInsertRows()
        elif new_count < old_count:
            self.endRemoveRows()
        if new_count:
            self.dataChanged.emit(
                self.index(0, 0), self.index(new_count - 1, len(self.HEADERS) - 1)
            )

    def rowCount(self, parent: AnyIndex = NO_PARENT) -> int:
        return 0 if parent.isValid() else self._row_count

    def columnCount(self, parent: AnyIndex = NO_PARENT) -> int:
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return self.HEADERS[section]
        return None

    def data(self, index: AnyIndex, role: int = Qt.DisplayRole):
        # The tooltip shows the same text: 64 bytes of FD data don't fit in the column.
        if role not in (Qt.DisplayRole, Qt.ToolTipRole) or not index.isValid():
            return None
        return self._text(self._rows[index.row()], index.column())

    def _text(self, row, column: int) -> str:
        raise NotImplementedError


class IdTable(FrameTable):
    HEADERS = ("ID", "Type", "Count", "Period (ms)", "Length", "Data")

    def _text(self, row: IdSummary, column: int) -> str:
        frame = row.latest
        match column:
            case 0:
                return format_id(frame)
            case 1:
                return format_kind(frame)
            case 2:
                return str(row.count)
            case 3:
                return "" if row.period_s is None else f"{row.period_s * 1e3:.1f}"
            case 4:
                return str(frame.length)
            case _:
                return frame.data.hex(" ").upper()


class TraceTable(FrameTable):
    """Newest first. Times are seconds since the connection."""

    HEADERS = ("Time (s)", "ID", "Type", "Length", "Data")

    def __init__(self) -> None:
        super().__init__()
        self.start_s = 0.0
        self._frames: deque[Frame] = deque(maxlen=TRACE_MAX_FRAMES)
        self._rows = self._frames

    def prepend(self, frames: list[Frame]) -> None:
        """Adds frames given oldest first."""
        if frames:
            self._frames.extendleft(frames)
            self.set_rows(self._frames)

    def clear(self) -> None:
        self._frames.clear()
        self.set_rows(self._frames)

    def _text(self, row: Frame, column: int) -> str:
        match column:
            case 0:
                return f"{row.time_s - self.start_s:.3f}"
            case 1:
                return format_id(row)
            case 2:
                return format_kind(row)
            case 3:
                return str(row.length)
            case _:
                return row.data.hex(" ").upper()


def make_view(model: FrameTable, column_widths: Sequence[int]) -> QTableView:
    view = QTableView()
    view.setModel(model)
    view.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
    view.setSelectionBehavior(QAbstractItemView.SelectRows)
    view.setWordWrap(False)
    view.verticalHeader().hide()
    view.verticalHeader().setDefaultSectionSize(view.fontMetrics().height() + 8)
    view.horizontalHeader().setStretchLastSection(True)
    view.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    for column, width in enumerate(column_widths):
        view.setColumnWidth(column, width)
    return view
