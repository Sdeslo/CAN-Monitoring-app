"""The Send tab's Replay page: a log's frames, sent again with their timing."""

import logging
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

import numpy as np
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from can_monitor.core.frame import Frame
from can_monitor.core.replay import LoggedFrames, Replay
from can_monitor.core.send_setup import SavedReplay
from can_monitor.core.sender import REPLAY_KEY, Sender
from can_monitor.database.live import LiveDecoder, frame_key
from can_monitor.logs.can_log import SUFFIXES, ReadCancelled, read_can_log
from can_monitor.ui.progress import Progress, run_with_progress
from can_monitor.ui.tables import format_id, make_editor_table
from can_monitor.ui.theme import fixed_font, set_icon, set_kind

logger = logging.getLogger(__name__)
HEADERS = ("Send", "ID", "Message", "Sent by", "Frames")
SEND, ID, MESSAGE, NODE, COUNT = range(len(HEADERS))
WIDTHS = (60, 110, 260, 200)
SPEEDS = (0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0)
TIME_WIDTH_PX = 90
BEHIND_SHOWN_S = 0.1
MAX_NAMED_CONFLICTS = 3
HINT = "Open a log with raw CAN frames to send them again, with the same time between them."


class ReplayPage(QWidget):
    toggled = Signal()

    def __init__(self, repeating_frames: Callable[[], list[Frame]]) -> None:
        super().__init__()
        self.is_simulated = False
        """No real device can react, so starting needs no confirmation."""
        self._repeating_frames = repeating_frames
        self._decoder: LiveDecoder | None = None
        self._sender: Sender | None = None
        self._can_send_fd = False
        self._log: LoggedFrames | None = None
        self._path: Path | None = None
        self._folder = ""
        self._examples: list[Frame] = []
        """A frame of each line of the table."""
        self._lines = np.empty(0, dtype=np.int64)
        """The table line of each frame of the log, or -1 on another channel."""
        self._replay: Replay | None = None
        self._playing_keys: set[tuple[int, bool]] = set()
        self._left_out = ""

        self._open = self._button("Open log…", "open", self._choose_log)
        self._open.setToolTip("An MF4, MDF, ASC or BLF file with raw CAN frames")
        self._summary = QLabel()
        set_kind(self._summary, "muted")
        self._channel = QComboBox()
        self._channel.setToolTip("The channel of the log to replay")
        self._channel.activated.connect(lambda _: self._fill_table())
        self._leave_out = self._button("Leave out a node…", None, self._show_nodes)
        self._leave_out.setToolTip(
            "Untick what a node of the DBC file sends, such as the device being tested: it sends "
            "these messages itself"
        )
        self._node_menu = QMenu(self)
        self._tick_all = self._button("Tick all", None, partial(self._tick, True))
        self._untick_all = self._button("Untick all", None, partial(self._tick, False))
        top = QHBoxLayout()
        top.addWidget(self._open)
        top.addWidget(self._summary, 1)
        for widget in (self._channel, self._leave_out, self._tick_all, self._untick_all):
            top.addWidget(widget)

        self._table = make_editor_table(HEADERS, WIDTHS)
        self._table.setSelectionMode(QAbstractItemView.NoSelection)
        self._table.setFocusPolicy(Qt.NoFocus)

        self._from, self._to = QLineEdit("0"), QLineEdit()
        self._speed = QComboBox()
        for speed in SPEEDS:
            self._speed.addItem(f"{speed:g}×", speed)
        self._speed.setCurrentIndex(SPEEDS.index(1.0))
        self._is_looping = QCheckBox("Loop")
        self._start = QPushButton("Play")
        set_kind(self._start, "primary")
        self._start.clicked.connect(self._toggle)
        self._pause = QPushButton("Pause")
        self._pause.clicked.connect(self._toggle_pause)
        self._status = QLabel(HINT)
        self._status.setWordWrap(True)
        set_kind(self._status, "muted")
        bottom = QHBoxLayout()
        bottom.addWidget(self._start)
        bottom.addWidget(self._pause)
        for widget in ("From", self._from, "to", self._to, "s", self._speed, self._is_looping):
            if isinstance(widget, str):
                widget = QLabel(widget)
                set_kind(widget, "muted")
            elif isinstance(widget, QLineEdit):
                widget.setFixedWidth(TIME_WIDTH_PX)
            bottom.addWidget(widget)
        bottom.addWidget(self._status, 1)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addLayout(top)
        layout.addWidget(self._table, 1)
        layout.addLayout(bottom)
        self._channel.hide()
        self._update_controls()

    def _button(self, text: str, icon: str | None, slot: Callable) -> QToolButton:
        button = QToolButton(text=text)
        if icon:
            button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            set_icon(button, icon)
        button.clicked.connect(lambda: slot())
        return button

    @property
    def is_running(self) -> bool:
        """Also while paused."""
        return self._replay is not None

    @property
    def messages(self) -> list[Frame]:
        """A frame of each message of the log."""
        return self._examples

    def set_connection(self, sender: Sender | None, can_send_fd: bool) -> None:
        """The former connection has already ended."""
        if self.is_running:
            self._end("Disconnected")
        self._sender, self._can_send_fd = sender, can_send_fd
        self._update_controls()

    def set_decoder(self, decoder: LiveDecoder) -> None:
        self._decoder = decoder
        self._show_names()

    def show_stopped(self) -> None:
        """The sender has already stopped."""
        if self.is_running:
            self._end("Stopped")

    def refresh(self) -> None:
        """Also while the page is hidden, to notice the end."""
        if not self.is_running:
            return
        # Read first: the sender lets go of it just after calling it finished.
        is_gone = self._sender.replay is not self._replay
        if is_gone:
            self._end("Finished" if self._replay.is_finished else "Stopped")
            self.toggled.emit()
        elif self.isVisible():
            self._set_status(*self._describe("Paused" if self._replay.is_paused else "Playing"))

    def open_log(self, path: Path) -> bool:
        title, opened = "Open a log", []

        def work(progress: Progress) -> None:
            opened.append(read_can_log(path, progress.is_cancelled))

        try:
            run_with_progress(self, title, f"Reading {path.name}…", work, is_measured=False)
        except ReadCancelled:
            return False
        except ValueError as error:
            QMessageBox.warning(self, title, str(error))
            return False
        except Exception:
            logger.exception("Reading the log %s failed.", path)
            QMessageBox.warning(self, title, "Unexpected error. The details are in the console.")
            return False
        self._log, self._path = opened[0], path
        self._summary.setText(
            f"{path.name}: {len(self._log):,} frames in {self._log.duration_s:.1f} s"
        )
        self._summary.setToolTip(str(path))
        self._from.setText("0")
        # Rounded up, so that the last frame is in.
        self._to.setText(f"{np.ceil(self._log.duration_s * 1000) / 1000:.3f}")
        self._channel.clear()
        self._channel.addItems(self._log.channel_names)
        self._channel.setVisible(self._channel.count() > 1)
        self._fill_table()
        self._set_status("Untick what must not be sent, then press Play.")
        return True

    def close_log(self) -> None:
        self._log = self._path = None
        self._examples = []
        self._table.setRowCount(0)
        self._summary.clear()
        self._channel.clear()
        self._channel.hide()
        self._from.setText("0")
        self._to.clear()
        self._speed.setCurrentIndex(SPEEDS.index(1.0))
        self._is_looping.setChecked(False)
        self._set_status(HINT)
        self._update_controls()

    def saved(self) -> SavedReplay | None:
        if self._path is None:
            return None
        return SavedReplay(
            self._path,
            self._channel.currentText(),
            tuple(
                frame_key(frame)
                for line, frame in enumerate(self._examples)
                if self._table.item(line, SEND).checkState() == Qt.Unchecked
            ),
            self._from.text(),
            self._to.text(),
            self._speed.currentData(),
            self._is_looping.isChecked(),
        )

    def load(self, saved: SavedReplay) -> bool:
        """False when the log can't be opened. The user has been told why."""
        if not self.open_log(saved.path):
            return False
        self._channel.setCurrentIndex(max(0, self._channel.findText(saved.channel)))
        self._fill_table()
        self._tick(False, set(saved.left_out))
        self._from.setText(saved.start)
        self._to.setText(saved.end)
        speed = saved.speed if saved.speed in SPEEDS else 1.0
        self._speed.setCurrentIndex(SPEEDS.index(speed))
        self._is_looping.setChecked(saved.is_looping)
        return True

    def _choose_log(self) -> None:
        kinds = " ".join(f"*{suffix}" for suffix in SUFFIXES)
        path, _ = QFileDialog.getOpenFileName(
            self, "Open a log", self._folder, f"CAN logs ({kinds})"
        )
        if path:
            self._folder = str(Path(path).parent)
            self.open_log(Path(path))

    def _fill_table(self) -> None:
        log = self._log
        rows = np.flatnonzero(log.channels == self._channel.currentIndex())
        # Standard IDs first, then extended ones.
        keys = log.ids[rows].astype(np.int64) | log.is_extended[rows].astype(np.int64) << 32
        _, firsts, lines, counts = np.unique(
            keys, return_index=True, return_inverse=True, return_counts=True
        )
        self._examples = [log.frame(rows[first]) for first in firsts]
        self._lines = np.full(len(log), -1)
        self._lines[rows] = lines
        self._table.setRowCount(0)
        self._table.setRowCount(len(firsts))
        for line, (frame, count) in enumerate(zip(self._examples, counts, strict=True)):
            for column, text in ((SEND, ""), (ID, format_id(frame)), (COUNT, f"{count:,}")):
                item = QTableWidgetItem(text)
                item.setFlags(Qt.ItemIsEnabled)
                self._table.setItem(line, column, item)
            send = self._table.item(line, SEND)
            send.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            send.setCheckState(Qt.Checked)
            self._table.item(line, ID).setFont(fixed_font())
        self._show_names()
        self._update_controls()

    def _nodes(self) -> dict[str, set[tuple[int, bool]]]:
        """What each node of the DBC file sends."""
        nodes = self._decoder.templates_by_node() if self._decoder else {}
        return {name: {frame_key(t.frame) for t in sent} for name, sent in nodes.items() if name}

    def _show_names(self) -> None:
        nodes = self._nodes()
        for line, frame in enumerate(self._examples):
            senders = (name for name, keys in nodes.items() if frame_key(frame) in keys)
            name = self._decoder.message_name(frame) if self._decoder else ""
            for column, text in ((MESSAGE, name), (NODE, ", ".join(senders))):
                item = QTableWidgetItem(text)
                item.setFlags(Qt.ItemIsEnabled)
                self._table.setItem(line, column, item)

    def _tick(self, is_ticked: bool, keys: set[tuple[int, bool]] | None = None, *_) -> None:
        """The messages with these keys, or all of them."""
        for line, frame in enumerate(self._examples):
            if keys is None or frame_key(frame) in keys:
                state = Qt.Checked if is_ticked else Qt.Unchecked
                self._table.item(line, SEND).setCheckState(state)

    def _show_nodes(self) -> None:
        self._node_menu.clear()
        in_log = {frame_key(frame) for frame in self._examples}
        for name, keys in self._nodes().items():
            if keys & in_log:
                action = self._node_menu.addAction(name)
                action.triggered.connect(partial(self._tick, False, keys))
        if self._node_menu.isEmpty():
            self._node_menu.addAction("The DBC file has no node for these messages").setEnabled(
                False
            )
        corner = self._leave_out.rect().bottomLeft()
        self._node_menu.popup(self._leave_out.mapToGlobal(corner))

    def _toggle(self) -> None:
        if self.is_running:
            self._sender.stop_replay()
            self._end("Stopped")
            self.toggled.emit()
            return
        if self._sender is None or self._log is None:
            return
        try:
            replay, keys, count, left_out = self._make_replay()
        except ValueError as error:
            self._set_status(str(error), "error")
            return
        sender = self._sender
        if not self.is_simulated and not self._confirm(count, len(keys)):
            return
        if self._sender is not sender:
            return  # The connection ended while the question was open.
        self._replay, self._playing_keys, self._left_out = replay, keys, left_out
        sender.start_replay(replay)
        self._update_controls()
        self._set_status("Starting…")
        self.toggled.emit()

    def _toggle_pause(self) -> None:
        if self._replay.is_paused:
            self._sender.resume_replay()
        else:
            self._sender.pause_replay()
        self._update_controls()

    def _make_replay(self) -> tuple[Replay, set[tuple[int, bool]], int, str]:
        """With the messages it sends, its frame count and what had to be left out. Raises
        ValueError with a message for the user."""
        log = self._log
        start_s, end_s = _seconds("From", self._from), _seconds("To", self._to)
        if start_s >= end_s and log.duration_s:
            raise ValueError("The end time must be after the start time.")
        # The last line, which stays False, is for the -1 of other channels.
        is_ticked = np.zeros(len(self._examples) + 1, dtype=bool)
        for line in range(len(self._examples)):
            is_ticked[line] = self._table.item(line, SEND).checkState() == Qt.Checked
        if not is_ticked.any():
            raise ValueError("Tick at least one message to send.")
        chosen = is_ticked[self._lines] & (log.times_s >= start_s) & (log.times_s <= end_s)
        left_out = ""
        if not self._can_send_fd and (fd_count := int(np.sum(chosen & log.is_fd))):
            chosen &= ~log.is_fd
            left_out = f"{fd_count:,} CAN FD frames left out: this connection can't send them."
        rows = np.flatnonzero(chosen)
        if not rows.size:
            raise ValueError(left_out or "The ticked messages have no frame between these times.")
        keys = {frame_key(self._examples[line]) for line in np.unique(self._lines[rows])}
        replay = Replay(
            log,
            rows,
            start_s,
            min(end_s, log.duration_s),
            self._speed.currentData(),
            self._is_looping.isChecked(),
        )
        return replay, keys, len(rows), left_out

    def _confirm(self, frame_count: int, message_count: int) -> bool:
        again = ", again and again until you stop it" if self._is_looping.isChecked() else ""
        answer = QMessageBox.warning(
            self,
            "Start the replay?",
            f"{frame_count:,} frames of {message_count:,} different messages will go out on the "
            f"bus{again}.\n\nDevices will act on them as if they were live. Only do this on a test "
            "bench, never on a vehicle or a machine in use.",
            QMessageBox.Ok | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        return answer == QMessageBox.Ok

    def _end(self, state: str) -> None:
        text, kind = self._describe(state)
        self._replay = None
        self._update_controls()
        self._set_status(text, kind)

    def _describe(self, state: str) -> tuple[str, str]:
        """Text and its kind."""
        position_s = self._replay.position_s(time.perf_counter())
        texts = [
            f"{state} at {position_s:.1f} s of the log. "
            f"{self._sender.counts[REPLAY_KEY]:,} frames sent."
        ]
        problems = []
        if self._replay.behind_s > BEHIND_SHOWN_S:
            problems.append(f"{self._replay.behind_s:.1f} s behind: frames couldn't leave in time.")
        if refused := self._sender.refused_counts[REPLAY_KEY]:
            problems.append(f"{refused:,} frames refused by the adapter.")
        if dropped := self._sender.dropped_counts[REPLAY_KEY]:
            texts.append(f"{dropped:,} dropped on purpose.")
        conflicts = [f for f in self._repeating_frames() if frame_key(f) in self._playing_keys]
        if conflicts and state in ("Playing", "Paused"):
            named = ", ".join(format_id(frame) for frame in conflicts[:MAX_NAMED_CONFLICTS])
            more = "…" if len(conflicts) > MAX_NAMED_CONFLICTS else ""
            problems.append(f"Also repeating in the list above: {named}{more}.")
        texts += [self._left_out] if self._left_out else []
        return " ".join(texts + problems), "error" if problems else "muted"

    def _update_controls(self) -> None:
        has_log = self._log is not None
        is_idle = not self.is_running
        self._start.setText("Play" if is_idle else "Stop")
        self._start.setEnabled(has_log and self._sender is not None)
        self._pause.setEnabled(not is_idle)
        self._pause.setText("Resume" if not is_idle and self._replay.is_paused else "Pause")
        self._open.setEnabled(is_idle)
        for widget in (
            self._channel,
            self._leave_out,
            self._tick_all,
            self._untick_all,
            self._table,
            self._from,
            self._to,
            self._speed,
            self._is_looping,
        ):
            widget.setEnabled(has_log and is_idle)

    def _set_status(self, text: str, kind: str = "muted") -> None:
        if text != self._status.text():
            self._status.setText(text)
        set_kind(self._status, kind)


def _seconds(label: str, box: QLineEdit) -> float:
    try:
        value = float(box.text().replace(",", "."))
    except ValueError:
        value = -1.0
    if not 0 <= value < float("inf"):
        raise ValueError(f"{label}: write a time in seconds, such as 12.5.")
    return value
