"""The look of the app: colours, style sheet and icons, light or dark like the system."""

from dataclasses import asdict, dataclass
from pathlib import Path
from string import Template

from PySide6.QtCore import QByteArray, QObject, QRectF, QSize, Qt
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QAbstractButton, QApplication, QWidget


@dataclass(frozen=True)
class Colors:
    window: str
    sidebar: str
    surface: str
    hover: str
    border: str
    text: str
    muted: str
    disabled: str
    accent: str
    accent_hover: str
    accent_text: str
    selection: str
    # Orange, because the accent is red: an error must not look like a button.
    danger: str
    success: str


LIGHT = Colors(
    window="#f5f6f8",
    sidebar="#eaecf1",
    surface="#ffffff",
    hover="#e3e6ec",
    border="#d5d9e1",
    text="#1c1f26",
    muted="#5f6673",
    disabled="#a3a9b5",
    accent="#c8142f",
    accent_hover="#a50f26",
    accent_text="#b01029",
    selection="#fadde1",
    danger="#b45309",
    success="#1b7f3b",
)
DARK = Colors(
    window="#16181d",
    sidebar="#101216",
    surface="#1e2127",
    hover="#2a2e37",
    border="#343944",
    text="#e6e8ec",
    muted="#9aa2b0",
    disabled="#5d6472",
    accent="#cf3044",
    accent_hover="#e04357",
    accent_text="#ff8f9a",
    selection="#58222b",
    danger="#ffb454",
    success="#5bc77a",
)

# No rule for the cells of the monitor's tables, which change 25 times a second: Qt paints cells
# much slower with one.
STYLE_SHEET = Template("""
QToolTip { background: $surface; color: $text; border: 1px solid $border; padding: 4px; }
QLabel[kind="muted"] { color: $muted; }
QLabel[kind="error"] { color: $danger; }
QLabel[kind="success"] { color: $success; }
QLabel[kind="heading"] { font-weight: 600; }
QLabel[kind="figure"], QLabel[kind="figure-error"] { font-size: 15pt; font-weight: 600; }
QLabel[kind="figure-error"] { color: $danger; }
QFrame[kind="card"] { background: $surface; border: 1px solid $border; border-radius: 8px; }
QFrame[kind="sidebar"] { background: $sidebar; border: none; border-right: 1px solid $border; }

QPushButton, QToolButton, QComboBox, QLineEdit {
    background: $surface; color: $text; border: 1px solid $border; border-radius: 6px;
    padding: 4px 10px; min-height: 20px;
}
QPushButton:hover, QToolButton:hover, QComboBox:hover { background: $hover; }
QPushButton:focus, QToolButton:focus, QComboBox:focus, QLineEdit:focus {
    border-color: $accent;
}
QPushButton:disabled, QToolButton:disabled, QComboBox:disabled, QLineEdit:disabled {
    color: $disabled; background: $window;
}
QPushButton { padding: 4px 16px; }
QToolButton { padding: 2px 10px 3px; }
QPushButton[kind="primary"], QPushButton:default {
    background: $accent; color: white; border-color: $accent; font-weight: 600;
}
QPushButton[kind="primary"]:hover, QPushButton:default:hover { background: $accent_hover; }
QPushButton[kind="primary"]:focus { border-color: $text; }
QPushButton[kind="primary"]:disabled { background: $hover; color: $disabled; border-color: $hover; }
QToolButton:checked { background: $selection; color: $accent_text; border-color: $accent; }
QToolButton[kind="nav"] {
    background: transparent; border-color: transparent; padding: 7px 10px; color: $muted;
}
QToolButton[kind="nav"]:hover { background: $hover; }
QToolButton[kind="nav"]:checked { background: $selection; color: $accent_text; font-weight: 600; }
QToolButton[kind="nav"]:focus { border-color: $accent; }

QToolBar { border: none; padding: 0; spacing: 2px; }
QToolBar::separator { background: $border; width: 1px; margin: 5px 5px; }
QToolBar QToolButton { background: transparent; border-color: transparent; padding: 4px 7px; }
QToolBar QToolButton:hover { background: $hover; }
QToolBar QToolButton:disabled { color: $disabled; background: transparent; }

QComboBox::drop-down { border: none; width: 22px; }
QComboBox::down-arrow { image: url("$chevron"); width: 12px; height: 12px; }
QComboBox QAbstractItemView { background: $surface; border: 1px solid $border; }

QTableView, QListWidget, QPlainTextEdit, QScrollArea {
    background: $surface; border: 1px solid $border; border-radius: 6px;
}
QTableView QLineEdit, QTableView QComboBox {
    border-radius: 0; padding: 0 4px; min-height: 0; border-color: $accent;
}
QCheckBox::indicator, QListWidget::indicator, QTableView[kind="editor"]::indicator {
    width: 14px; height: 14px; border: 1px solid $muted; border-radius: 3px; background: $surface;
}
QCheckBox::indicator:checked, QListWidget::indicator:checked,
QTableView[kind="editor"]::indicator:checked {
    background: $accent; border-color: $accent; image: url("$check");
}
QHeaderView { background: $surface; border: none; }
QHeaderView::section {
    background: $surface; color: $muted; border: none; border-bottom: 1px solid $border;
    padding: 5px 4px;
}
QTableCornerButton::section { background: $surface; border: none; }

QStatusBar { background: $sidebar; color: $text; border-top: 1px solid $border; }
QStatusBar::item { border: none; }
QStatusBar QLabel { padding: 3px 12px; }

QProgressBar { background: $hover; border: none; border-radius: 3px; }
QProgressBar::chunk { background: $accent; border-radius: 3px; }

QSplitter::handle { background: transparent; }
QSplitter::handle:hover { background: $border; }
QScrollBar { background: transparent; }
QScrollBar:vertical { width: 12px; }
QScrollBar:horizontal { height: 12px; }
QScrollBar::handle { background: $disabled; border-radius: 4px; margin: 2px; }
QScrollBar::handle:vertical { min-height: 28px; }
QScrollBar::handle:horizontal { min-width: 28px; }
QScrollBar::handle:hover { background: $muted; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
""")

# Strokes on a 24 x 24 grid.
ICONS = {
    "monitor": "M3 12h4l3-8 4 16 3-8h4",
    "database": "M4 6a8 3 0 0 0 16 0a8 3 0 0 0-16 0v12a8 3 0 0 0 16 0V6M4 12a8 3 0 0 0 16 0",
    "logs": "M4 4v16h16M7 15l4-5 4 3 5-7",
    "rescan": "M20 12a8 8 0 1 1-2.5-5.8L20 8.5M20 4v4.5h-4.5",
    "pause": "M8 5v14M16 5v14",
    "rescale": "M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5",
    "send": "M21 3L3 10l7 3 3 7zM10 13L21 3",
    "record": "M12 5a7 7 0 1 0 0 14a7 7 0 1 0 0-14z",
    "stop": "M7 7h10v10H7z",
    "device": "M9 3v5M15 3v5M6 8h12v5a6 6 0 0 1-12 0zM12 19v3",
    "add": "M12 5v14M5 12h14",
    "clear": "M5 7h14M10 7V4h4v3M7 7l1 13h8l1-13",
    "new": "M6 3h8l4 4v14H6zM14 3v4h4",
    "open": "M3 19V5h6l2 3h9v3M3 19l3-8h16l-3 8z",
    "save": "M4 4h12l4 4v12H4zM8 4v5h7V4M8 20v-6h8v6",
    "undo": "M9 6L4 11l5 5M4 11h10a5 5 0 0 1 0 10h-3",
    "collapsed": "M9 6l6 6-6 6",
    "expanded": "M6 9l6 6 6-6",
    "redo": "M15 6l5 5-5 5M20 11H10a5 5 0 0 0 0 10h3",
}
ICON_PIXELS = 64
ARROW_COLOR = "#8a91a0"  # Readable on light and dark, like chevron.svg.
TOOLBAR_ICON_SIZE = QSize(17, 17)
FOLDER = Path(__file__).parent
FIXED_FONTS = ["Cascadia Mono", "Consolas", "DejaVu Sans Mono", "monospace"]


def apply_theme(app: QApplication) -> None:
    """Follows the system, also when it switches while the app runs."""
    # Drawn by Qt itself, so Windows and Linux look the same and every rule above applies.
    app.setStyle("Fusion")
    _use_system_colors(app)
    app.styleHints().colorSchemeChanged.connect(lambda _: _use_system_colors(app))


def _use_system_colors(app: QApplication) -> None:
    is_dark = app.styleHints().colorScheme() == Qt.ColorScheme.Dark
    use_colors(app, DARK if is_dark else LIGHT)


def use_colors(app: QApplication, colors: Colors) -> None:
    app.setPalette(_palette(colors))
    # A style sheet only takes images from files.
    images = {name: (FOLDER / f"{name}.svg").as_posix() for name in ("chevron", "check")}
    app.setStyleSheet(STYLE_SHEET.substitute(asdict(colors), **images))
    for window in app.topLevelWidgets():
        for item in window.findChildren(QObject):
            if name := item.property("iconName"):
                set_icon(item, name)


def _palette(colors: Colors) -> QPalette:
    palette = QPalette()
    for role, color in (
        (QPalette.Window, colors.window),
        (QPalette.WindowText, colors.text),
        (QPalette.Base, colors.surface),
        (QPalette.AlternateBase, colors.window),
        (QPalette.Text, colors.text),
        (QPalette.PlaceholderText, colors.muted),
        (QPalette.Button, colors.surface),
        (QPalette.ButtonText, colors.text),
        (QPalette.ToolTipBase, colors.surface),
        (QPalette.ToolTipText, colors.text),
        (QPalette.Mid, colors.border),
        (QPalette.Highlight, colors.selection),
        (QPalette.HighlightedText, colors.text),
        (QPalette.Accent, colors.accent),
        (QPalette.Link, colors.accent_text),
    ):
        palette.setColor(role, QColor(color))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        palette.setColor(QPalette.Disabled, role, QColor(colors.disabled))
    return palette


def fixed_font() -> QFont:
    font = QFont(QApplication.font())
    font.setFamilies(FIXED_FONTS)
    font.setStyleHint(QFont.Monospace)
    return font


def set_kind(widget: QWidget, kind: str) -> None:
    """Picks the style sheet rules for this kind of widget."""
    if widget.property("kind") != kind:
        widget.setProperty("kind", kind)
        # Qt only looks at properties when it polishes a widget.
        widget.style().unpolish(widget)
        widget.style().polish(widget)


def set_icon(item: QAction | QAbstractButton, name: str) -> None:
    palette = QApplication.palette()
    icon = QIcon(_draw(name, palette.color(QPalette.Text)))
    icon.addPixmap(_draw(name, palette.color(QPalette.Disabled, QPalette.Text)), QIcon.Disabled)
    icon.addPixmap(_draw(name, palette.color(QPalette.Link)), QIcon.Normal, QIcon.On)
    item.setIcon(icon)
    item.setProperty("iconName", name)


def arrow(name: str) -> QIcon:
    return QIcon(_draw(name, QColor(ARROW_COLOR)))


def tick_box(color: QColor | None) -> QIcon:
    """Ticked and filled with the color, or empty without one."""
    box = '<rect x="4" y="4" width="16" height="16" rx="3"'
    if color is None:
        return QIcon(_render(f'{box} fill="none" stroke="{ARROW_COLOR}" stroke-width="1.8"/>'))
    tick = '<path d="M8 12l3 3 5-6" fill="none" stroke="#16181d" stroke-width="2.4"/>'
    return QIcon(_render(f'{box} fill="{color.name()}"/>{tick}'))


def _draw(name: str, color: QColor) -> QPixmap:
    return _render(
        f'<path d="{ICONS[name]}" fill="none" stroke="{color.name()}" stroke-width="1.8" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
    )


def _render(shapes: str) -> QPixmap:
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">{shapes}</svg>'
    pixmap = QPixmap(ICON_PIXELS, ICON_PIXELS)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    QSvgRenderer(QByteArray(svg.encode())).render(painter, QRectF(pixmap.rect()))
    painter.end()
    return pixmap
