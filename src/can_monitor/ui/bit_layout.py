from cantools.database.can import Message, Signal
from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtCore import Signal as QtSignal
from PySide6.QtGui import QColor, QFont, QMouseEvent, QPainter, QPaintEvent, QPalette, QPen
from PySide6.QtWidgets import QToolTip, QWidget

from can_monitor.database.layout import can_share_bits, signal_bits

CELL_WIDTH = 46
CELL_HEIGHT = 24
LABEL_WIDTH = 56
HEADER_HEIGHT = 22
OVERLAP_COLOR = QColor(220, 40, 40)
DIMMED_ALPHA = 90


def signal_color(index: int) -> QColor:
    """Hues a golden angle apart, so neighbouring signals differ."""
    return QColor.fromHsv((index * 137) % 360, 120, 225)


class BitLayout(QWidget):
    """One row per byte, bit 7 on the left, as in Vector's tools."""

    signal_clicked = QtSignal(object)

    def __init__(self) -> None:
        super().__init__()
        self._message: Message | None = None
        self._selected: Signal | None = None
        self._owners: dict[int, list[Signal]] = {}
        self.setMouseTracking(True)
        self.setBackgroundRole(QPalette.Base)

    def show_message(self, message: Message | None, selected: Signal | None) -> None:
        self._message, self._selected = message, selected
        self._owners = {}
        for signal in message.signals if message else []:
            for bit in signal_bits(signal):
                self._owners.setdefault(bit, []).append(signal)
        self.resize(self.sizeHint())
        self.update()

    def sizeHint(self) -> QSize:
        rows = self._message.length if self._message else 0
        return QSize(LABEL_WIDTH + 8 * CELL_WIDTH + 1, HEADER_HEIGHT + rows * CELL_HEIGHT + 1)

    def paintEvent(self, event: QPaintEvent) -> None:
        if not self._message:
            return
        painter = QPainter(self)
        palette = self.palette()
        dim_text = palette.color(QPalette.PlaceholderText)
        painter.setPen(dim_text)
        for column in range(8):
            header = self._cell(0, column).translated(0, -HEADER_HEIGHT)
            painter.drawText(header, Qt.AlignCenter, str(7 - column))
        colors = {id(s): signal_color(i) for i, s in enumerate(self._message.signals)}
        small = QFont(painter.font())
        small.setPointSizeF(painter.font().pointSizeF() * 0.75)
        for row in range(self._message.length):
            painter.setPen(dim_text)
            label = QRect(0, self._cell(row, 0).top(), LABEL_WIDTH - 6, CELL_HEIGHT)
            painter.drawText(label, Qt.AlignRight | Qt.AlignVCenter, f"Byte {row}")
            for column in range(8):
                self._paint_cell(painter, row, column, colors, small)
        self._paint_names(painter)

    def _paint_cell(
        self, painter: QPainter, row: int, column: int, colors: dict[int, QColor], small: QFont
    ) -> None:
        palette = self.palette()
        bit = row * 8 + 7 - column
        rect = self._cell(row, column)
        owners = self._owners.get(bit, [])
        is_overlap = any(
            not can_share_bits(a, b) for i, a in enumerate(owners) for b in owners[i + 1 :]
        )
        if is_overlap:
            fill = OVERLAP_COLOR
        elif owners:
            fill = QColor(colors[id(self._shown(owners))])
            if self._is_dimmed(owners):
                fill.setAlpha(DIMMED_ALPHA)
        else:
            fill = palette.color(QPalette.Base)
        painter.fillRect(rect, fill)
        painter.setPen(QPen(palette.color(QPalette.Mid)))
        painter.drawRect(rect)
        if self._selected in owners:
            painter.setPen(QPen(palette.color(QPalette.Text), 2))
            painter.drawRect(rect.adjusted(1, 1, -1, -1))
        painter.save()
        painter.setFont(small)
        number_color = palette.color(QPalette.PlaceholderText)
        if is_overlap or (owners and not self._is_dimmed(owners)):
            number_color = QColor(0, 0, 0, 130)
        painter.setPen(number_color)
        inner = rect.adjusted(3, 1, -3, -1)
        painter.drawText(inner, Qt.AlignRight | Qt.AlignBottom, str(bit))
        if any(signal.start == bit for signal in owners):
            painter.drawText(inner, Qt.AlignLeft | Qt.AlignTop, "▸")
        painter.restore()

    def _is_dimmed(self, owners: list[Signal]) -> bool:
        return self._selected is not None and self._selected not in owners

    def _shown(self, owners: list[Signal]) -> Signal:
        """Multiplexed signals share bits: show the selected one, else the first."""
        return self._selected if self._selected in owners else owners[0]

    def _shown_at(self, bit: int) -> Signal | None:
        owners = self._owners.get(bit, [])
        is_overlap = any(
            not can_share_bits(a, b) for i, a in enumerate(owners) for b in owners[i + 1 :]
        )
        return None if not owners or is_overlap else self._shown(owners)

    def _paint_names(self, painter: QPainter) -> None:
        """Each signal's name over its first run of cells within a row."""
        named = set()
        for row in range(self._message.length):
            column = 0
            while column < 8:
                shown = self._shown_at(row * 8 + 7 - column)
                if shown is None or id(shown) in named:
                    column += 1
                    continue
                end = column
                while end + 1 < 8 and self._shown_at(row * 8 + 7 - (end + 1)) is shown:
                    end += 1
                run = self._cell(row, column).united(self._cell(row, end))
                rect = run.adjusted(4, 0, -4, -6)
                text = painter.fontMetrics().elidedText(shown.name, Qt.ElideRight, rect.width())
                # A dimmed colour is close to the background's, which may be dark.
                is_dimmed = self._is_dimmed([shown])
                painter.setPen(self.palette().color(QPalette.Text) if is_dimmed else Qt.black)
                painter.drawText(rect, Qt.AlignLeft | Qt.AlignVCenter, text)
                named.add(id(shown))
                column = end + 1

    def _cell(self, row: int, column: int) -> QRect:
        x = LABEL_WIDTH + column * CELL_WIDTH
        return QRect(x, HEADER_HEIGHT + row * CELL_HEIGHT, CELL_WIDTH, CELL_HEIGHT)

    def _bit_at(self, point: QPoint) -> int | None:
        if not self._message or point.x() < LABEL_WIDTH or point.y() < HEADER_HEIGHT:
            return None
        row = (point.y() - HEADER_HEIGHT) // CELL_HEIGHT
        column = (point.x() - LABEL_WIDTH) // CELL_WIDTH
        if row >= self._message.length or column >= 8:
            return None
        return row * 8 + 7 - column

    def mousePressEvent(self, event: QMouseEvent) -> None:
        owners = self._owners.get(self._bit_at(event.position().toPoint()), [])
        if owners:
            # Clicking an overlap again selects the next signal on it.
            index = owners.index(self._selected) + 1 if self._selected in owners else 0
            self.signal_clicked.emit(owners[index % len(owners)])

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        bit = self._bit_at(event.position().toPoint())
        if bit is None:
            QToolTip.hideText()
            return
        names = ", ".join(signal.name for signal in self._owners.get(bit, [])) or "unused"
        QToolTip.showText(event.globalPosition().toPoint(), f"Bit {bit}: {names}", self)
