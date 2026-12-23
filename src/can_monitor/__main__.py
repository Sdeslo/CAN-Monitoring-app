import logging
import sys

from PySide6.QtWidgets import QApplication

from can_monitor.ui.main_window import MainWindow
from can_monitor.ui.theme import apply_theme


def main() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    app = QApplication(sys.argv)
    apply_theme(app)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
