"""An open database, its edits and their undo history. Knows nothing about the window."""

import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cantools
from cantools.database import Database
from cantools.database.can import Message, Node, Signal

from can_monitor.database.checks import FLOAT_BITS
from can_monitor.database.fields import (
    FLOAT,
    MODE_MULTIPLEXER,
    MODE_SIGNAL,
    Field,
    Mode,
    parse_name,
)
from can_monitor.database.layout import first_free_bit, uses_extended_multiplexing

# What Vector tools write. A character outside it can't be saved.
ENCODING = "cp1252"
BACKUP_SUFFIX = ".bak"
NO_NODE = "Vector__XXX"


@dataclass(frozen=True)
class Edit:
    description: str
    apply: Callable[[], None]
    revert: Callable[[], None]


class Document:
    def __init__(self, database: Database | None = None, path: Path | None = None) -> None:
        self.database = database or Database(strict=False)
        self.path = path
        self._undo: list[Edit] = []
        self._redo: list[Edit] = []
        self._saved_at: int | None = 0
        self._has_backup = False
        self.revision = 0
        """Goes up with every change, undo and redo, so readers know when to look again."""

    @classmethod
    def open(cls, path: Path) -> "Document":
        """Raises ValueError with a readable reason when the file can't be read."""
        try:
            database = cantools.database.load_file(
                path, database_format="dbc", encoding=ENCODING, strict=False, sort_signals=None
            )
        except (OSError, UnicodeDecodeError, cantools.database.UnsupportedDatabaseFormatError) as e:
            raise ValueError(f"{path.name} can't be read: {e}") from e
        return cls(database, path)

    @property
    def is_modified(self) -> bool:
        return self._saved_at != len(self._undo)

    @property
    def undo_text(self) -> str | None:
        return self._undo[-1].description if self._undo else None

    @property
    def redo_text(self) -> str | None:
        return self._redo[-1].description if self._redo else None

    def undo(self) -> None:
        if self._undo:
            edit = self._undo.pop()
            edit.revert()
            self._refresh()
            self._redo.append(edit)

    def redo(self) -> None:
        if self._redo:
            edit = self._redo.pop()
            edit.apply()
            self._refresh()
            self._undo.append(edit)

    def set_field(self, item: Message | Signal, field: Field, text: str) -> None:
        """Raises ValueError when the text is not valid for this field."""
        value = field.parse(text)
        if field.key == "mode":
            value = self._resolve_mode(item, value)
        self.set_value(item, field, value)

    def set_value(self, item: Message | Signal, field: Field, value: Any) -> None:
        old = field.get(item)
        if value == old:
            return
        new_nodes = [
            Node(name)
            for name in (value if field.key in ("senders", "receivers") else [])
            if name not in {node.name for node in self.database.nodes}
        ]

        if isinstance(item, Signal) and field.key in ("value_type", "length"):
            is_float = value == FLOAT if field.key == "value_type" else item.is_float
            length = value if field.key == "length" else item.length
            if is_float and length not in FLOAT_BITS:
                # A DBC file has no way to store it.
                raise ValueError("A float signal has 32 or 64 bits.")
            if is_float and item.is_multiplexer:
                raise ValueError("A multiplexer holds a whole number, not a float.")

        renames = (
            self._signal_references(item, old, value)
            if isinstance(item, Signal) and field.key == "name"
            else []
        )

        def apply() -> None:
            field.set(item, value)
            self.database.nodes.extend(new_nodes)
            for rename in renames:
                rename(old, value)

        def revert() -> None:
            field.set(item, old)
            for node in new_nodes:
                self.database.nodes.remove(node)
            for rename in renames:
                rename(value, old)

        self._do(Edit(f"Change {field.header.lower()} of {item.name}", apply, revert))

    def add_message(self) -> Message:
        used_ids = {m.frame_id for m in self.database.messages if not m.is_extended_frame}
        frame_id = next(i for i in range(0x100, 0x800) if i not in used_ids)
        message = Message(
            frame_id, self._unique_name("NewMessage", self.database.messages), 8, [], strict=False
        )
        self._insert(self.database.messages, message, f"Add {message.name}")
        return message

    def delete_message(self, message: Message) -> None:
        self._remove(self.database.messages, message, f"Delete {message.name}")

    def add_signal(self, message: Message) -> Signal:
        name = self._unique_name("NewSignal", message.signals)
        start = first_free_bit(message.signals, 8 * message.length)
        length = min(8, max(1, 8 * message.length - start))
        signal = Signal(name, start, length)
        self._insert(message.signals, signal, f"Add {name} to {message.name}")
        return signal

    def delete_signal(self, message: Message, signal: Signal) -> None:
        """Raises ValueError for a multiplexer that still selects signals."""
        selected = [s.name for s in message.signals if s.multiplexer_signal == signal.name]
        if signal.is_multiplexer and selected:
            raise ValueError(f"{signal.name} selects {', '.join(selected)}: delete those first.")
        index = message.signals.index(signal)
        groups = [g for g in message.signal_groups or [] if signal.name in g.signal_names]
        positions = [g.signal_names.index(signal.name) for g in groups]

        def apply() -> None:
            message.signals.remove(signal)
            for group in groups:
                group.signal_names.remove(signal.name)

        def revert() -> None:
            message.signals.insert(index, signal)
            for group, position in zip(groups, positions, strict=True):
                group.signal_names.insert(position, signal.name)

        self._do(Edit(f"Delete {signal.name}", apply, revert))

    def message_of(self, signal: Signal) -> Message:
        return next(m for m in self.database.messages if signal in m.signals)

    def _resolve_mode(self, signal: Signal, choice: str | tuple[int, ...]) -> Mode:
        """Turns the chosen mode into the signal's multiplexing, within DBC's simple
        multiplexing: one multiplexer per message. Raises ValueError otherwise."""
        message = self.message_of(signal)
        if uses_extended_multiplexing(message):
            raise ValueError(
                "This message uses extended multiplexing, which the editor can't change yet."
            )
        others = [s for s in message.signals if s.is_multiplexer and s is not signal]
        selected = [s.name for s in message.signals if s.multiplexer_signal == signal.name]
        if signal.is_multiplexer and selected and choice != MODE_MULTIPLEXER:
            raise ValueError(
                f"{signal.name} selects {', '.join(selected)}: give them another mode first."
            )
        if choice == MODE_SIGNAL:
            return (False, None, None)
        if others:
            if choice == MODE_MULTIPLEXER:
                raise ValueError(f"{others[0].name} is already the multiplexer of this message.")
            return (False, tuple(choice), others[0].name)
        if choice == MODE_MULTIPLEXER:
            if signal.is_float:
                raise ValueError("A multiplexer holds a whole number, not a float.")
            return (True, None, None)
        raise ValueError("Make one signal of this message the Multiplexer first.")

    def _signal_references(self, signal: Signal, old: str, new: str) -> list[Callable]:
        """Signal groups and multiplexed signals name their signals: a rename must follow."""
        message = self.message_of(signal)
        renames: list[Callable] = []
        for group in message.signal_groups or []:
            if old in group.signal_names:
                index = group.signal_names.index(old)
                renames.append(lambda a, b, g=group, i=index: g.signal_names.__setitem__(i, b))
        for other in message.signals:
            if other.multiplexer_signal == old:
                renames.append(lambda a, b, o=other: setattr(o, "multiplexer_signal", b))
        return renames

    def node_users(self, name: str) -> int:
        """Messages that send it plus signals that receive it."""
        messages = self.database.messages
        senders = sum(name in m.senders for m in messages)
        return senders + sum(name in (s.receivers or []) for m in messages for s in m.signals)

    def edit_nodes(self, rows: list[tuple[Node | None, str]]) -> None:
        """Makes the node list these rows: (existing node or None for a new one, name).
        Renames and removals follow into every message, signal and environment variable.
        Raises ValueError for an invalid or repeated name."""
        names = [parse_name(name) for _, name in rows]
        repeated = {name for name in names if names.count(name) > 1}
        if repeated:
            raise ValueError(f"{', '.join(sorted(repeated))} is used twice.")
        kept = {id(node) for node, _ in rows if node is not None}
        renamed = {node.name: name for node, name in rows if node is not None}
        removed = {node.name for node in self.database.nodes if id(node) not in kept}
        before = self._node_state()
        nodes = [node or Node(name) for node, name in rows]

        def rename(names: list[str]) -> list[str]:
            return [renamed.get(name, name) for name in names if name not in removed]

        after = (
            nodes,
            [name for name in names],
            [rename(senders) for senders in before[2]],
            [rename(receivers) for receivers in before[3]],
            # DBC writes Vector__XXX for "no node"; an empty access list would not be valid.
            [rename(access) or [NO_NODE] for access in before[4]],
        )
        if after[1] == before[1] and after[0] == before[0]:
            return
        self._do(
            Edit(
                "Edit nodes",
                lambda: self._set_node_state(after),
                lambda: self._set_node_state(before),
            )
        )

    def _signals(self) -> list[Signal]:
        return [signal for message in self.database.messages for signal in message.signals]

    def _environment_variables(self) -> list:
        dbc = self.database.dbc
        return list(dbc.environment_variables.values()) if dbc else []

    def _node_state(self) -> tuple:
        """Everything a node edit changes, copied so it can be put back."""
        return (
            list(self.database.nodes),
            [node.name for node in self.database.nodes],
            [list(message.senders) for message in self.database.messages],
            [list(signal.receivers or []) for signal in self._signals()],
            [list(variable.access_nodes or []) for variable in self._environment_variables()],
        )

    def _set_node_state(self, state: tuple) -> None:
        nodes, names, senders, receivers, access = state
        self.database.nodes[:] = nodes
        for node, name in zip(nodes, names, strict=True):
            node.name = name
        for message, value in zip(self.database.messages, senders, strict=True):
            message.senders[:] = value
        for signal, value in zip(self._signals(), receivers, strict=True):
            signal.receivers = list(value)
        for variable, value in zip(self._environment_variables(), access, strict=True):
            variable.access_nodes[:] = value

    def save(self, path: Path | None = None) -> None:
        """Before the first save over the opened file, keeps a copy of it next to it.
        Raises ValueError with a readable reason."""
        target = path or self.path
        if target is None:
            raise ValueError("Choose where to save the database.")
        try:
            text = self.database.as_dbc_string(sort_signals=None, sort_attribute_signals=None)
        except Exception as error:
            raise ValueError(f"The database can't be written as DBC: {error!r}") from error
        try:
            data = text.encode(ENCODING)
        except UnicodeEncodeError as error:
            character = text[error.start]
            raise ValueError(
                f'"{character}" can\'t be stored in a DBC file. Replace it and save again.'
            ) from None
        try:
            if target == self.path and not self._has_backup and target.exists():
                shutil.copy2(target, target.with_name(target.name + BACKUP_SUFFIX))
                self._has_backup = True
            # Written beside the target first, so a failure never leaves half a file.
            temporary = target.with_name(target.name + ".saving")
            temporary.write_bytes(data)
            os.replace(temporary, target)
        except OSError as error:
            raise ValueError(f"{target.name} can't be saved: {error.strerror}.") from error
        if target != self.path:
            self.path = target
            self._has_backup = False
        self._saved_at = len(self._undo)

    def _insert(self, items: list, item: Any, description: str) -> None:
        self._do(Edit(description, lambda: items.append(item), lambda: items.remove(item)))

    def _remove(self, items: list, item: Any, description: str) -> None:
        index = items.index(item)
        self._do(Edit(description, lambda: items.remove(item), lambda: items.insert(index, item)))

    def _do(self, edit: Edit) -> None:
        edit.apply()
        try:
            self._refresh()
        except Exception as error:
            edit.revert()
            self._refresh()
            raise ValueError(f"That change can't be made: {error}") from error
        self._undo.append(edit)
        if self._saved_at is not None and self._saved_at > len(self._undo) - 1:
            self._saved_at = None  # The saved state was in the discarded redo history.
        self._redo.clear()

    def _refresh(self) -> None:
        self.revision += 1
        self.database.refresh()

    @staticmethod
    def _unique_name(base: str, items: list) -> str:
        names = {item.name for item in items}
        return next(f"{base}{n}" for n in range(1, len(names) + 2) if f"{base}{n}" not in names)
