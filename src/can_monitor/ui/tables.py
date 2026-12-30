from collections import deque
from collections.abc import Iterable, Sequence
from typing import NamedTuple

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QPersistentModelIndex,
    Qt,
)
from PySide6.QtCore import Signal as QtSignal
from PySide6.QtGui import (
    QColor,
    QIcon,
    QKeySequence,
    QPainter,
    QPaintEvent,
    QPalette,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QHeaderView,
    QTableView,
    QTableWidget,
)

from can_monitor.core.frame import Frame
from can_monitor.core.traffic import TRACE_MAX_FRAMES, IdSummary
from can_monitor.database.live import SEPARATOR, LiveDecoder, SignalKey, frame_key
from can_monitor.ui.theme import ICON_PIXELS, arrow, fixed_font, set_kind, tick_box

type AnyIndex = QModelIndex | QPersistentModelIndex
NO_PARENT = QModelIndex()
ROW_PADDING_PX = 12
ARROWS = {True: "expanded", False: "collapsed"}
NO_VALUE = "–"
DATABASE_HEADERS = ("Message", "Signals")
FIXED_FONT_HEADERS = ("ID", "Data", "Signals")


def format_id(frame: Frame) -> str:
    return f"{frame.can_id:08X}" if frame.is_extended else f"{frame.can_id:03X}"


def format_kind(frame: Frame) -> str:
    parts = ["Tx"] if frame.is_sent else []
    parts.append("Ext" if frame.is_extended else "Std")
    if frame.is_remote:
        parts.append("remote")
    if frame.is_fd:
        parts.append("FD+BRS" if frame.has_bit_rate_switch else "FD")
    return " ".join(parts)


def _row_key(frame: Frame) -> tuple[int, bool, bool]:
    return *frame_key(frame), frame.is_sent


class FrameTable(QAbstractTableModel):
    """Rows are replaced all at once: Qt only asks for the visible ones, so only those are
    decoded."""

    HEADERS: tuple[str, ...] = ()
    ID_COLUMN = 0

    def __init__(self) -> None:
        super().__init__()
        self.decoder: LiveDecoder | None = None
        self._fixed_font = fixed_font()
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
        if role == Qt.ForegroundRole and index.column() == self.ID_COLUMN:
            return QApplication.palette().brush(QPalette.Link)
        if role == Qt.FontRole and self.HEADERS[index.column()] in FIXED_FONT_HEADERS:
            return self._fixed_font
        # The tooltip shows the same text: 64 bytes of FD data don't fit in the column.
        if role not in (Qt.DisplayRole, Qt.ToolTipRole) or not index.isValid():
            return None
        row = self._rows[index.row()]
        match self.HEADERS[index.column()]:
            case "Message":
                return self.decoder.message_name(self._frame(row)) if self.decoder else ""
            case "Signals":
                texts = self.decoder.signal_texts(self._frame(row)) if self.decoder else []
                if role == Qt.DisplayRole:
                    return SEPARATOR.join(texts)
                return "\n".join(" ".join(text.split()) for text in texts)
        return self._text(row, index.column())

    def _frame(self, row) -> Frame:
        raise NotImplementedError

    def set_decoder(self, decoder: LiveDecoder) -> None:
        self.decoder = decoder

    def _text(self, row, column: int) -> str:
        raise NotImplementedError


class SignalRow(NamedTuple):
    key: SignalKey
    value: str


class IdTable(FrameTable):
    """One row per ID. A row whose message has signals expands into one row per signal."""

    HEADERS = (
        "ID",
        "Message",
        "Type",
        "Count",
        "Time (s)",
        "Delta (ms)",
        "Period (ms)",
        "Length",
        "Data",
        "Signals",
    )
    HINTS = {
        "Type": "Tx: sent by this app. Std or Ext: 11-bit or 29-bit ID.",
        "Time (s)": "When the last frame arrived, since the connection",
        "Delta (ms)": "Between the last two frames.\n"
        "USB delivers frames in groups, which adds a few milliseconds of error.",
        "Period (ms)": "Average time between frames",
    }
    signal_toggled = QtSignal(object)

    def __init__(self, graph_colors: dict[SignalKey, QColor]) -> None:
        super().__init__()
        self.start_s = 0.0
        self._graph_colors = graph_colors
        self._boxes: dict[str | None, QIcon] = {}
        self._summaries: Sequence[IdSummary] = ()
        self._expanded: set[tuple[int, bool, bool]] = set()
        # The last value of each signal of the expanded messages: a multiplexed signal isn't in
        # every frame.
        self._values: dict[tuple[int, bool, bool], dict[str, str]] = {}
        # As large as the arrows, so that every ID starts at the same place.
        blank = QPixmap(ICON_PIXELS, ICON_PIXELS)
        blank.fill(Qt.transparent)
        self._no_arrow = QIcon(blank)
        self._arrows = {is_open: arrow(name) for is_open, name in ARROWS.items()}

    def set_decoder(self, decoder: LiveDecoder) -> None:
        self.decoder = decoder
        self._values.clear()
        self.set_rows(self._summaries)

    def set_rows(self, rows: Sequence[IdSummary]) -> None:
        self._summaries = rows
        shown: list[IdSummary | SignalRow] = []
        for summary in rows:
            shown.append(summary)
            if self._is_expanded(summary.latest):
                shown += self._signal_rows(summary.latest)
        super().set_rows(shown)

    def note(self, frames: Iterable[Frame]) -> None:
        """Takes the values of frames that a newer one with the same ID hides: it may carry
        other multiplexed signals."""
        if self._expanded:
            for frame in frames:
                if self._is_expanded(frame) and self.decoder.is_multiplexed(frame):
                    self._keep_values(frame)

    def forget_values(self) -> None:
        self._values.clear()

    def toggle(self, index: AnyIndex) -> None:
        """Opens or closes a message, or adds or removes the graph of a signal."""
        row = self._rows[index.row()] if index.isValid() else None
        if isinstance(row, SignalRow):
            self.signal_toggled.emit(row.key)
        elif isinstance(row, IdSummary) and self._has_signals(row.latest):
            self._expanded ^= {_row_key(row.latest)}
            self._values.pop(_row_key(row.latest), None)
            self.set_rows(self._summaries)

    def is_signal(self, index: AnyIndex) -> bool:
        return index.isValid() and isinstance(self._rows[index.row()], SignalRow)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):
        if role == Qt.ToolTipRole and orientation == Qt.Horizontal:
            return self.HINTS.get(self.HEADERS[section])
        return super().headerData(section, orientation, role)

    def data(self, index: AnyIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        row, header = self._rows[index.row()], self.HEADERS[index.column()]
        if isinstance(row, SignalRow):
            if role == Qt.BackgroundRole:
                return QApplication.palette().brush(QPalette.AlternateBase)
            if role == Qt.FontRole:
                return self._fixed_font
            if role == Qt.DecorationRole and header == "Data":
                return self._box(self._graph_colors.get(row.key))
            if role == Qt.ToolTipRole and header in ("Data", "Signals"):
                return f"{row.key.name} {row.value.strip()}\nClick to add or remove its graph."
            if role == Qt.DisplayRole:
                return {"Data": row.key.name, "Signals": row.value}.get(header)
            return None
        if role == Qt.DecorationRole and header == "ID" and not self.decoder_is_empty:
            if not self._has_signals(row.latest):
                return self._no_arrow
            return self._arrows[self._is_expanded(row.latest)]
        if role == Qt.DisplayRole and header == "Signals" and self._is_expanded(row.latest):
            return ""  # They are right below.
        return super().data(index, role)

    def _box(self, color: QColor | None) -> QIcon:
        name = color.name() if color else None
        if name not in self._boxes:
            self._boxes[name] = tick_box(color)
        return self._boxes[name]

    @property
    def decoder_is_empty(self) -> bool:
        return self.decoder is None or self.decoder.is_empty

    def _has_signals(self, frame: Frame) -> bool:
        return self.decoder is not None and bool(self.decoder.signal_names(frame))

    def _is_expanded(self, frame: Frame) -> bool:
        return _row_key(frame) in self._expanded and self._has_signals(frame)

    def _keep_values(self, frame: Frame) -> dict[str, str]:
        values = self._values.setdefault(_row_key(frame), {})
        values.update(self.decoder.signal_values(frame, is_aligned=True))
        return values

    def _signal_rows(self, frame: Frame) -> list[SignalRow]:
        values = self._keep_values(frame)
        names = self.decoder.signal_names(frame)
        return [
            SignalRow(SignalKey(*frame_key(frame), name), values.get(name, NO_VALUE))
            for name in names
        ]

    def _frame(self, row: IdSummary) -> Frame:
        return row.latest

    def _text(self, row: IdSummary, column: int) -> str:
        frame = row.latest
        match column:
            case 0:
                return format_id(frame)
            case 2:
                return format_kind(frame)
            case 3:
                return f"{row.count:,}"
            case 4:
                return f"{frame.time_s - self.start_s:.3f}"
            case 5:
                return "" if row.delta_s is None else f"{row.delta_s * 1e3:.1f}"
            case 6:
                return "" if row.period_s is None else f"{row.period_s * 1e3:.1f}"
            case 7:
                return str(frame.length)
            case _:
                return frame.data.hex(" ").upper()


class TraceTable(FrameTable):
    """Newest first. Times are seconds since the connection."""

    HEADERS = ("Time (s)", "ID", "Message", "Type", "Length", "Data", "Signals")
    ID_COLUMN = 1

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

    def _frame(self, row: Frame) -> Frame:
        return row

    def clear(self) -> None:
        self._frames.clear()
        self.set_rows(self._frames)

    def _text(self, row: Frame, column: int) -> str:
        match column:
            case 0:
                return f"{row.time_s - self.start_s:.3f}"
            case 1:
                return format_id(row)
            case 3:
                return format_kind(row)
            case 4:
                return str(row.length)
            case _:
                return row.data.hex(" ").upper()


class LinedTableView(QTableView):
    """Only has lines between rows, which Qt's own grid can't do."""

    def __init__(self) -> None:
        super().__init__()
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(self.fontMetrics().height() + ROW_PADDING_PX)
        self.horizontalHeader().setStretchLastSection(True)
        self.horizontalHeader().setHighlightSections(False)
        self.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if not self.model() or not self.model().rowCount():
            return
        painter = QPainter(self.viewport())
        painter.setPen(self.palette().color(QPalette.Mid))
        height = self.verticalHeader().defaultSectionSize()
        last = self.model().rowCount() - 1
        bottom = min(self.viewport().height(), self.rowViewportPosition(last) + height)
        for y in range(self.rowViewportPosition(self.rowAt(0)) + height - 1, bottom, height):
            painter.drawLine(0, y, self.viewport().width(), y)
        painter.end()


def make_view(model: FrameTable, column_widths: Sequence[int]) -> QTableView:
    view = LinedTableView()
    view.setModel(model)
    for column, width in enumerate(column_widths):
        view.setColumnWidth(column, width)
    return view


def make_expandable(view: QTableView, table: IdTable) -> None:
    """Opens and closes a message with a click on its ID, a double click elsewhere, or Enter. A
    signal is picked with a click or Enter."""

    def clicked(index: AnyIndex) -> None:
        if index.column() == table.ID_COLUMN or table.is_signal(index):
            table.toggle(index)

    def double_clicked(index: AnyIndex) -> None:
        # Not where the two clicks have already been counted.
        if index.column() != table.ID_COLUMN and not table.is_signal(index):
            table.toggle(index)

    view.clicked.connect(clicked)
    view.doubleClicked.connect(double_clicked)
    for key in (Qt.Key_Return, Qt.Key_Enter):
        shortcut = QShortcut(QKeySequence(key), view)
        shortcut.setContext(Qt.WidgetShortcut)
        shortcut.activated.connect(lambda: table.toggle(view.currentIndex()))


def make_editor_table(headers: tuple[str, ...], widths: tuple[int, ...]) -> QTableWidget:
    table = QTableWidget(0, len(headers))
    set_kind(table, "editor")
    table.setHorizontalHeaderLabels(headers)
    table.setShowGrid(False)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(2 * ROW_PADDING_PX + table.fontMetrics().height())
    header: QHeaderView = table.horizontalHeader()
    header.setStretchLastSection(True)
    header.setHighlightSections(False)
    header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    for column, width in enumerate(widths):
        table.setColumnWidth(column, width)
    return table
