"""The Send tab's Checks page: whether a device reacts to a fault as it should."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from can_monitor.core.checks import COMPARISONS, Check, Goal, Verdict
from can_monitor.core.frame import Frame
from can_monitor.core.send_setup import MAX_WINDOW_MS, SavedCheck
from can_monitor.core.traffic import Traffic
from can_monitor.database.fields import parse_integer
from can_monitor.database.live import LiveDecoder, SignalKey, frame_key
from can_monitor.ui.faults_page import FaultLine, FaultsPage
from can_monitor.ui.tables import make_editor_table
from can_monitor.ui.theme import set_icon, set_kind

HEADERS = ("After the fault", "The device", "Result", "Passed", "")
FAULT, RULE, RESULT, RUNS, START = range(len(HEADERS))
WIDTHS = (230, 330, 300, 80)
HINT = (
    "Only counts what other devices send. The time starts at the first frame the fault hits, and "
    "is precise to a few milliseconds."
)
KINDS = {Verdict.PASSED: "success", Verdict.FAILED: "error"}


@dataclass
class _Line:
    fault_line: FaultLine
    frame: Frame
    """Of the message that holds the signal, for its ID."""
    signal: str
    goal: Goal
    comparison: str
    target: str
    window_ms: int
    check: Check = field(init=False)
    run_count: int = 0
    pass_count: int = 0

    def __post_init__(self) -> None:
        self.check = Check(self.goal, self.comparison, self.window_ms / 1000)

    @property
    def rule(self) -> str:
        time_word = "within" if self.goal is Goal.REACH else "for"
        return (
            f"{self.signal} {self.goal.value} {self.comparison} {self.target} "
            f"{time_word} {self.window_ms:,} ms"
        )


class ChecksPage(QWidget):
    def __init__(self, faults: FaultsPage, traffic: Traffic) -> None:
        super().__init__()
        self._faults, self._traffic = faults, traffic
        self._seen_total = traffic.total
        self._decoder: LiveDecoder | None = None
        self._lines: list[_Line] = []
        faults.started.connect(self._fault_started)
        faults.stopped.connect(self._fault_stopped)
        faults.removed.connect(self._fault_removed)
        faults.active_changed.connect(self._update_buttons)

        add = self._button("Add check…", "add", self._add)
        remove = self._button("Remove", "clear", self._remove)
        remove.setToolTip("Remove the selected checks")
        self._status = QLabel()
        self._status.setWordWrap(True)
        self._show_status(HINT)
        bar = QHBoxLayout()
        bar.addWidget(add)
        bar.addWidget(remove)
        bar.addWidget(self._status, 1)
        self._table = make_editor_table(HEADERS, WIDTHS)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addLayout(bar)
        layout.addWidget(self._table, 1)

    def _button(self, text: str, icon: str, slot: Callable) -> QToolButton:
        button = QToolButton(text=text)
        button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        set_icon(button, icon)
        button.clicked.connect(lambda: slot())
        return button

    def set_decoder(self, decoder: LiveDecoder) -> None:
        self._decoder = decoder

    def set_connection(self) -> None:
        """A new one, or none. The former one has already ended."""
        for line in self._lines:
            line.check.abandon("the connection ended")
            line.check.forget()
            self._show(line)

    def saved(self) -> list[SavedCheck]:
        return [
            SavedCheck(
                self._faults.lines.index(line.fault_line),
                *frame_key(line.frame),
                line.signal,
                line.goal,
                line.comparison,
                line.target,
                line.window_ms,
            )
            for line in self._lines
        ]

    def refresh(self) -> None:
        """Also while the page is hidden."""
        if not self._lines:
            self._seen_total = self._traffic.total
            return
        seen = self._seen_total
        frames, self._seen_total = self._traffic.frames_since(seen)
        is_incomplete = len(frames) < self._seen_total - seen
        now_s = time.time()
        by_key: dict[tuple[int, bool], list[Frame]] = {
            frame_key(line.frame): [] for line in self._lines
        }
        for frame in frames:
            # Our own frames say nothing about the device: a replay can hold its old answers.
            if not frame.is_sent and (kept := by_key.get(frame_key(frame))) is not None:
                kept.append(frame)
        for line in self._lines:
            values = [
                (frame.time_s, value)
                for frame in by_key[frame_key(line.frame)]
                if (value := self._decoder.physical_value(frame, line.signal)) is not None
            ]
            if is_incomplete and line.check.verdict is Verdict.RUNNING:
                line.check.abandon("frames were missed, or cleared from the Monitor")
                self._show(line)
            was_running = line.check.verdict is Verdict.RUNNING
            line.check.update(values, line.fault_line.first_hit_s, now_s)
            if was_running and line.check.verdict is not Verdict.RUNNING:
                if line.check.verdict in KINDS:
                    line.run_count += 1
                    line.pass_count += line.check.verdict is Verdict.PASSED
                self._show(line)

    def add(
        self,
        fault_line: FaultLine,
        frame: Frame,
        signal: str,
        goal: Goal,
        comparison: str,
        target: str,
        window_ms: int,
    ) -> None:
        line = _Line(fault_line, frame, signal, goal, comparison, target, window_ms)
        self._lines.append(line)
        row = self._table.rowCount()
        self._table.insertRow(row)
        for column, text in (
            (FAULT, self._faults.label(fault_line)),
            (RULE, line.rule),
            (RUNS, ""),
        ):
            item = QTableWidgetItem(text)
            item.setToolTip(text)
            item.setFlags(item.flags() & ~Qt.ItemIsEditable)
            self._table.setItem(row, column, item)
        self._table.setCellWidget(row, RESULT, QLabel())
        start = QToolButton()
        start.setToolTip("Starts or stops the fault, with all its checks")
        start.clicked.connect(partial(self._faults.toggle, fault_line))
        self._table.setCellWidget(row, START, start)
        self._table.selectRow(row)
        self._show(line)
        self._update_buttons()

    def _add(self) -> None:
        signals = {
            (self._decoder.message_name(template.frame), name): template.frame
            for template in self._decoder.templates()
            for name in self._decoder.signal_names(template.frame)
        }
        if not self._faults.lines or not signals:
            missing = "First add a fault, in the Faults page."
            if self._faults.lines:
                missing = "The DBC file has no signals. Pick another one in “Decode with”."
            self._show_status(missing, "error")
            return
        self._show_status(HINT)
        dialog = CheckDialog(self, self._faults, signals, self._decoder)
        if dialog.exec():
            self.add(*dialog.chosen)

    def _remove(self) -> None:
        rows = {index.row() for index in self._table.selectedIndexes()}
        self._remove_rows(sorted(rows))

    def _remove_rows(self, rows: list[int]) -> None:
        fault_lines = [self._lines[row].fault_line for row in rows]
        for row in reversed(rows):
            del self._lines[row]
            self._table.removeRow(row)
        for fault_line in fault_lines:
            self._summarize(fault_line)

    def _of(self, fault_line: FaultLine) -> list[_Line]:
        return [line for line in self._lines if line.fault_line is fault_line]

    def _fault_started(self, fault_line: FaultLine) -> None:
        for line in self._of(fault_line):
            try:
                target = self._decoder.parse_value(line.frame, line.signal, line.target)
            except ValueError as error:
                line.check.start(0.0)
                line.check.abandon(str(error))
            else:
                line.check.start(target)
            self._show(line)

    def _fault_stopped(self, fault_line: FaultLine) -> None:
        """Once it has hit a frame, the device still has the rest of its time to react."""
        if fault_line.first_hit_s is None:
            for line in self._of(fault_line):
                line.check.abandon("the fault hit no frame")
                self._show(line)

    def _fault_removed(self, fault_line: FaultLine) -> None:
        self._remove_rows(
            [i for i, line in enumerate(self._lines) if line.fault_line is fault_line]
        )

    def _show(self, line: _Line) -> None:
        row = self._lines.index(line)
        verdict = line.check.verdict
        label: QLabel = self._table.cellWidget(row, RESULT)
        text = self._describe(line)
        label.setText(text)
        label.setToolTip(text)
        set_kind(label, KINDS.get(verdict, "muted"))
        runs = f"{line.pass_count} of {line.run_count}" if line.run_count else ""
        self._table.item(row, RUNS).setText(runs)
        self._summarize(line.fault_line)

    def _describe(self, line: _Line) -> str:
        check = line.check
        if check.verdict is Verdict.NOT_RUN:
            return check.verdict.value
        if check.verdict is Verdict.RUNNING:
            return "Running…"
        if check.reason:
            return f"{check.verdict.value}: {check.reason}"
        value = self._decoder.value_text(line.frame, line.signal, check.value)
        if check.after_s is not None:
            return f"{check.verdict.value}: {value} after {1000 * check.after_s:.0f} ms"
        return f"{check.verdict.value}: still {value} after {line.window_ms:,} ms"

    def _summarize(self, fault_line: FaultLine) -> None:
        """On the Faults page, so that both needn't be watched."""
        verdicts = [line.check.verdict for line in self._of(fault_line)]
        text, kind = "", "muted"
        if Verdict.RUNNING in verdicts:
            text = "Running…"
        elif verdicts and set(verdicts) != {Verdict.NOT_RUN}:
            passed = verdicts.count(Verdict.PASSED)
            text = f"{passed} of {len(verdicts)} passed"
            if passed == len(verdicts):
                kind = "success"
            elif Verdict.FAILED in verdicts:
                kind = "error"
        self._faults.show_checks(fault_line, text, kind)

    def _update_buttons(self, *_) -> None:
        for row, line in enumerate(self._lines):
            button = self._table.cellWidget(row, START)
            button.setText("Stop" if line.fault_line.fault else "Start")
            button.setEnabled(self._faults.is_connected)

    def _show_status(self, text: str, kind: str = "muted") -> None:
        self._status.setText(text)
        set_kind(self._status, kind)


class CheckDialog(QDialog):
    def __init__(
        self,
        parent: QWidget,
        faults: FaultsPage,
        signals: dict[tuple[str, str], Frame],
        decoder: LiveDecoder,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add a check")
        self.setMinimumWidth(520)
        self._decoder, self._fault_lines = decoder, faults.lines
        self._signals = [(frame, name) for (_, name), frame in signals.items()]
        self.chosen: tuple | None = None
        self._fault = QComboBox()
        self._fault.addItems([faults.label(line) for line in self._fault_lines])
        self._signal = QComboBox(editable=True)
        self._signal.setInsertPolicy(QComboBox.NoInsert)
        self._signal.addItems([f"{message}.{name}" for message, name in signals])
        self._signal.lineEdit().setPlaceholderText("Type a part of its name")
        completer = self._signal.completer()
        completer.setCompletionMode(QCompleter.PopupCompletion)
        completer.setFilterMode(Qt.MatchContains)
        self._signal.setCurrentIndex(-1)
        self._signal.currentTextChanged.connect(self._fill_values)
        self._goal = QComboBox()
        for goal in Goal:
            self._goal.addItem(goal.value, goal)
        self._goal.setToolTip(
            "Reach: it reacts in time. Stay: it copes with the fault without a reaction."
        )
        self._comparison = QComboBox()
        self._comparison.addItems(list(COMPARISONS))
        self._target = QComboBox(editable=True)
        self._target.setInsertPolicy(QComboBox.NoInsert)
        self._unit = QLabel()
        rule = QHBoxLayout()
        rule.addWidget(self._goal)
        rule.addWidget(self._comparison)
        rule.addWidget(self._target, 1)
        rule.addWidget(self._unit)
        self._window = QLineEdit("200")
        self._error = QLabel()
        self._error.setWordWrap(True)
        set_kind(self._error, "error")
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._try_accept)
        buttons.rejected.connect(self.reject)
        form = QFormLayout()
        form.addRow("After the fault", self._fault)
        form.addRow("Signal", self._signal)
        form.addRow("", rule)
        form.addRow("Within / for (ms)", self._window)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self._error)
        layout.addWidget(buttons)

    def _chosen_signal(self) -> tuple[Frame, str] | None:
        index = self._signal.findText(self._signal.currentText().strip())
        return self._signals[index] if index >= 0 else None

    def _fill_values(self) -> None:
        chosen = self._chosen_signal()
        self._target.clear()
        self._unit.setText("")
        if chosen:
            frame, name = chosen
            unit, names = self._decoder.unit_and_names(SignalKey(*frame_key(frame), name))
            self._target.addItems(list(names.values()))
            self._unit.setText(unit)

    def _try_accept(self) -> None:
        chosen = self._chosen_signal()
        target = self._target.currentText().strip()
        try:
            if chosen is None:
                raise ValueError("Signal: choose one from the list.")
            if not target:
                raise ValueError("Write the value to compare with.")
            self._decoder.parse_value(*chosen, target)
            try:
                window_ms = parse_integer(1, MAX_WINDOW_MS)(self._window.text())
            except ValueError as error:
                raise ValueError(f"Within / for: {error}") from None
        except ValueError as error:
            self._error.setText(str(error))
            return
        self.chosen = (
            self._fault_lines[self._fault.currentIndex()],
            *chosen,
            self._goal.currentData(),
            self._comparison.currentText(),
            target,
            window_ms,
        )
        self.accept()
