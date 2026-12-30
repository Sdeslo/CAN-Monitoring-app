from collections.abc import Callable
from pathlib import Path

from PySide6.QtWidgets import QFileDialog, QMenu, QMessageBox, QToolButton

from can_monitor.core.send_setup import SUFFIX, SendSetup, read_setup, write_setup

FILE_FILTER = f"Send setups (*{SUFFIX})"
MAX_NAME_LENGTH = 24


class SetupMenu(QToolButton):
    def __init__(
        self, current: Callable[[], SendSetup], load: Callable[[SendSetup], list[str]]
    ) -> None:
        """load() replaces everything, and returns what it couldn't bring back."""
        super().__init__()
        self._current, self._load = current, load
        self._path: Path | None = None
        self._saved = SendSetup()
        self._menu = QMenu(self)
        for text, slot in (
            ("New", self.new),
            ("Open…", self._choose),
            ("Save", self.save),
            ("Save as…", self.save_as),
        ):
            self._menu.addAction(text).triggered.connect(lambda _, slot=slot: slot())
        self.clicked.connect(lambda: self._menu.popup(self.mapToGlobal(self.rect().bottomLeft())))
        self.refresh()

    @property
    def is_modified(self) -> bool:
        return self._current() != self._saved

    def refresh(self) -> None:
        text, tip = "Setup…", "Open or save the messages, the replay, the faults and the checks"
        if self._path:
            name = self._path.stem
            if len(name) > MAX_NAME_LENGTH:
                name = name[: MAX_NAME_LENGTH - 1] + "…"
            text, tip = f"{name}{' *' if self.is_modified else ''}", str(self._path)
        if text != self.text():
            self.setText(text)
        self.setToolTip(tip)

    def new(self) -> None:
        if self.confirm_discard():
            # The DBC file stays: it is as likely to be needed for the next setup.
            self._replace(SendSetup(self._current().database), None)

    def open_path(self, path: Path) -> None:
        try:
            setup = read_setup(path)
        except ValueError as error:
            QMessageBox.warning(self, "Open a setup", str(error))
            return
        if missing := self._replace(setup, path):
            QMessageBox.warning(
                self,
                "Open a setup",
                "Not everything could be opened:\n\n"
                + "\n".join(missing)
                + "\n\nSaving over this setup would leave it out.",
            )

    def save(self) -> bool:
        return self._write(self._path) if self._path else self.save_as()

    def save_as(self) -> bool:
        chosen, _ = QFileDialog.getSaveFileName(
            self, "Save the setup", str(self._path or ""), FILE_FILTER
        )
        if not chosen:
            return False
        path = Path(chosen)
        if path.suffix.lower() != SUFFIX:
            path = path.with_name(path.name + SUFFIX)
            # The dialog only asked about the name without its ending.
            if path.exists():
                answer = QMessageBox.question(
                    self, "Replace the file?", f"{path.name} already exists."
                )
                if answer != QMessageBox.Yes:
                    return False
        return self._write(path)

    def confirm_discard(self, is_closing: bool = False) -> bool:
        """True when nothing would be lost, or the user saved or dropped it. When closing, only a
        setup that has a file counts: a few messages to try something out aren't worth asking."""
        if not self.is_modified or (is_closing and not self._path):
            return True
        name = self._path.name if self._path else "a file"
        answer = QMessageBox.question(
            self,
            "Unsaved setup",
            f"Save the messages, replay, faults and checks of the Send tab to {name}?",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Save,
        )
        if answer == QMessageBox.Save:
            return self.save()
        return answer == QMessageBox.Discard

    def _choose(self) -> None:
        if not self.confirm_discard():
            return
        folder = str(self._path.parent) if self._path else ""
        chosen, _ = QFileDialog.getOpenFileName(self, "Open a setup", folder, FILE_FILTER)
        if chosen:
            self.open_path(Path(chosen))

    def _replace(self, setup: SendSetup, path: Path | None) -> list[str]:
        missing = self._load(setup)
        self._path, self._saved = path, self._current()
        self.refresh()
        return missing

    def _write(self, path: Path) -> bool:
        setup = self._current()
        try:
            write_setup(path, setup)
        except ValueError as error:
            QMessageBox.warning(self, "Save the setup", str(error))
            return False
        self._path, self._saved = path, setup
        self.refresh()
        return True
