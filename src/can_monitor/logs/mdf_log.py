"""Reads MF4/MDF logs and decodes their raw CAN frames with a DBC database."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

import numpy as np
from asammdf import MDF
from cantools.database import Database
from cantools.database.can import Message, Signal

from can_monitor.database.fields import physical_value_names
from can_monitor.database.layout import signal_bits

MAX_BYTES = 64
MAX_CLASSIC_BYTES = 8
MAX_VALUE_NAMES = 256
FD_LENGTHS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)
EXTENDED_FLAG = 0x8000_0000
ID_MASK = 0x1FFF_FFFF
# ASAM MDF bus logging channels: raw frames, not signals to plot.
BUS_EVENT_PREFIXES = ("CAN_DataFrame", "CAN_RemoteFrame", "CAN_ErrorFrame", "CAN_OverloadFrame")


@dataclass
class Trace:
    name: str
    source: str
    """The message it was decoded from, or the log's channel group."""
    unit: str
    timestamps: np.ndarray
    values: np.ndarray
    value_names: dict[float, str] = field(default_factory=dict)
    """By value as plotted, after the factor and the offset."""

    @property
    def label(self) -> str:
        return f"{self.name} ({self.source})" if self.source else self.name


@dataclass
class Frames:
    timestamps: np.ndarray
    ids: np.ndarray
    is_extended: np.ndarray
    lengths: np.ndarray
    data: np.ndarray
    """uint8, MAX_BYTES columns, zero past each frame's length."""

    def __len__(self) -> int:
        return len(self.ids)


class BusFrames(NamedTuple):
    """What Frames leaves out too: remote frames, and what sending a frame again needs."""

    timestamps: np.ndarray
    ids: np.ndarray
    is_extended: np.ndarray
    lengths: np.ndarray
    data: np.ndarray
    channels: np.ndarray
    is_remote: np.ndarray
    is_fd: np.ndarray
    has_bit_rate_switch: np.ndarray
    is_sent: np.ndarray


@dataclass
class Decoded:
    traces: list[Trace]
    frame_count: int
    decoded_count: int
    unknown_ids: list[tuple[int, bool]]
    """(ID, is extended) of frames the database has no message for."""
    short_count: int
    """Frames too short for some of their message's signals."""


@dataclass(frozen=True)
class ChannelRef:
    """A channel of a log that is already decoded, read only when plotted."""

    name: str
    source: str
    group: int
    index: int

    @property
    def label(self) -> str:
        return f"{self.name} ({self.source})" if self.source else self.name


class LogFile:
    def __init__(self, path: Path) -> None:
        """Raises ValueError when the file can't be read."""
        try:
            self._mdf = MDF(path)
        except Exception as error:
            raise ValueError(f"{path.name} isn't a readable MF4/MDF file: {error}") from error
        self.path = path

    def close(self) -> None:
        self._mdf.close()

    def frames(self) -> Frames | None:
        """All raw CAN frames, in time order, or None when the log has none."""
        parts = [self._group_frames(group) for group, _ in self._where("CAN_DataFrame.ID")]
        parts = [part for part in parts if len(part)]
        if not parts:
            return None
        joined = Frames(*(np.concatenate([getattr(p, f) for p in parts]) for f in _FRAME_FIELDS))
        order = np.argsort(joined.timestamps, kind="stable")
        return Frames(*(getattr(joined, f)[order] for f in _FRAME_FIELDS))

    def bus_frames(self) -> list[BusFrames]:
        """Per channel group, each in time order."""
        return [
            self._bus_group(group, event)
            for event in ("CAN_DataFrame", "CAN_RemoteFrame")
            for group, _ in self._where(f"{event}.ID")
        ]

    def _bus_group(self, group: int, event: str) -> BusFrames:
        frames = self._group_frames(group, event)
        count, is_remote = len(frames), event == "CAN_RemoteFrame"

        def flags(name: str) -> np.ndarray:
            values = self._component(f"{event}.{name}", group)
            if values is None:
                return np.zeros(count, dtype=bool)
            if values.dtype.kind == "S":  # Dir can be written as Rx and Tx.
                return np.char.lower(values) == b"tx"
            return values.astype(bool)

        channels = self._component(f"{event}.BusChannel", group)
        return BusFrames(
            frames.timestamps,
            frames.ids,
            frames.is_extended,
            frames.lengths,
            frames.data,
            np.ones(count, dtype=np.uint8) if channels is None else channels.astype(np.uint8),
            np.full(count, is_remote),
            flags("EDL") | (frames.lengths > MAX_CLASSIC_BYTES),
            flags("BRS"),
            flags("Dir"),
        )

    def channels(self) -> list[ChannelRef]:
        """Channels that are already signals, such as a log decoded by its logger."""
        found = []
        for group_index, group in enumerate(self._mdf.groups):
            master = self._mdf.masters_db.get(group_index)
            source = _group_name(group)
            for index, channel in enumerate(group.channels):
                if index == master or channel.name.startswith(BUS_EVENT_PREFIXES):
                    continue
                found.append(ChannelRef(channel.name, source, group_index, index))
        return found

    def read(self, channel: ChannelRef) -> Trace:
        signal = self._mdf.get(channel.name, group=channel.group, index=channel.index)
        values = signal.samples
        value_names: dict[int, str] = {}
        if values.dtype.kind not in "biuf":
            # Text from a value table: plot the numbers under it, named by the table.
            signal = self._mdf.get(channel.name, group=channel.group, index=channel.index, raw=True)
            values = signal.samples
            value_names = _value_names(signal.conversion, values)
        if values.dtype.kind not in "biuf" or values.ndim != 1:
            values = np.full(len(signal.timestamps), np.nan)
        return Trace(
            channel.name,
            channel.source,
            signal.unit or "",
            np.asarray(signal.timestamps, dtype=float),
            values.astype(float),
            value_names,
        )

    def _where(self, name: str) -> list[tuple[int, int]]:
        return list(self._mdf.whereis(name))

    def _component(self, name: str, group: int) -> np.ndarray | None:
        indexes = [index for g, index in self._where(name) if g == group]
        if not indexes:
            return None
        return self._mdf.get(name, group=group, index=indexes[0]).samples

    def _group_frames(self, group: int, event: str = "CAN_DataFrame") -> Frames:
        index = next(i for g, i in self._where(f"{event}.ID") if g == group)
        id_signal = self._mdf.get(f"{event}.ID", group=group, index=index)
        raw_ids = id_signal.samples.astype(np.uint64)
        data = _byte_rows(self._component(f"{event}.DataBytes", group), len(raw_ids))
        ide = self._component(f"{event}.IDE", group)
        is_extended = (raw_ids & EXTENDED_FLAG) != 0
        if ide is not None:
            is_extended |= ide.astype(bool)
        lengths = self._component(f"{event}.DataLength", group)
        # A remote frame has no data, only a length it announces.
        if lengths is None or event == "CAN_RemoteFrame":
            dlc = self._component(f"{event}.DLC", group)
            lengths = (
                np.take(FD_LENGTHS, np.clip(dlc.astype(int), 0, 15))
                if dlc is not None
                else np.full(len(raw_ids), data.shape[1])
            )
        lengths = np.minimum(lengths.astype(np.uint8), MAX_BYTES)
        return Frames(
            np.asarray(id_signal.timestamps, dtype=float),
            (raw_ids & ID_MASK).astype(np.uint32),
            is_extended,
            lengths,
            data,
        )


_FRAME_FIELDS = ("timestamps", "ids", "is_extended", "lengths", "data")


def _group_name(group) -> str:
    try:
        name = group.channel_group.acq_name
    except AttributeError:
        name = ""
    return name or ""


def _value_names(conversion, raw: np.ndarray) -> dict[int, str]:
    if conversion is None or raw.dtype.kind not in "iu" or raw.ndim != 1:
        return {}
    present = np.unique(raw)
    if len(present) > MAX_VALUE_NAMES:
        return {}  # Not a value table worth labelling an axis with.
    try:
        texts = conversion.convert(present)
    except Exception:
        return {}
    names = {}
    for value, text in zip(present.tolist(), texts, strict=True):
        if isinstance(text, bytes):
            text = text.decode("utf-8", errors="replace")
        if isinstance(text, str) and text.strip():
            names[int(value)] = text.strip()
    return names


def _byte_rows(samples: np.ndarray | None, count: int) -> np.ndarray:
    rows = np.zeros((count, MAX_BYTES), dtype=np.uint8)
    if samples is None:
        return rows
    if samples.ndim == 2:
        width = min(samples.shape[1], MAX_BYTES)
        rows[:, :width] = samples[:, :width]
        return rows
    for i, value in enumerate(samples):  # Variable length data (CAN FD), one bytes per frame.
        chunk = bytes(value)[:MAX_BYTES]
        rows[i, : len(chunk)] = np.frombuffer(chunk, dtype=np.uint8)
    return rows


def decode(frames: Frames, database: Database) -> Decoded:
    """Every signal of every message in the database, decoded from the frames it matches.
    The database applies to every bus of the log."""
    traces: list[Trace] = []
    is_known = np.zeros(len(frames), dtype=bool)
    is_short = np.zeros(len(frames), dtype=bool)
    for message in database.messages:
        rows = np.flatnonzero(
            (frames.ids == message.frame_id) & (frames.is_extended == message.is_extended_frame)
        )
        if not rows.size:
            continue
        is_known[rows] = True
        message_traces, short = _decode_message(message, frames, rows)
        traces += message_traces
        is_short[rows[short]] = True
    keys = frames.ids[~is_known].astype(np.uint64) | (
        frames.is_extended[~is_known].astype(np.uint64) << np.uint64(32)
    )
    unknown = [(int(key) & ID_MASK, bool(key >> 32)) for key in np.unique(keys)]
    return Decoded(
        traces,
        len(frames),
        int(is_known.sum()),
        sorted(unknown, key=lambda pair: (pair[1], pair[0])),
        int(is_short.sum()),
    )


def _decode_message(
    message: Message, frames: Frames, rows: np.ndarray
) -> tuple[list[Trace], np.ndarray]:
    bits = np.unpackbits(frames.data[rows], axis=1, bitorder="little")
    lengths_bits = frames.lengths[rows].astype(int) * 8
    raw: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for signal in message.signals:
        positions = signal_bits(signal)
        fits = lengths_bits > max(positions)
        raw[signal.name] = (_raw_values(bits[:, positions], signal), fits)

    present_cache: dict[str, np.ndarray] = {}

    def present(signal: Signal, depth: int = 0) -> np.ndarray:
        if signal.name in present_cache:
            return present_cache[signal.name]
        mask = raw[signal.name][1].copy()
        if signal.multiplexer_ids:
            multiplexer = next(
                (s for s in message.signals if s.name == signal.multiplexer_signal), None
            )
            if multiplexer is None or depth > len(message.signals):
                mask[:] = False
            else:
                selector = raw[multiplexer.name][0]
                mask &= present(multiplexer, depth + 1) & np.isin(selector, signal.multiplexer_ids)
        present_cache[signal.name] = mask
        return mask

    traces = []
    short = np.zeros(len(rows), dtype=bool)
    for signal in message.signals:
        short |= ~raw[signal.name][1]
        mask = present(signal)
        value = raw[signal.name][0][mask]
        physical = value * signal.scale + signal.offset
        traces.append(
            Trace(
                signal.name,
                message.name,
                signal.unit or "",
                frames.timestamps[rows][mask],
                np.asarray(physical, dtype=float),
                physical_value_names(signal),
            )
        )
    return traces, short


def _raw_values(bits: np.ndarray, signal: Signal) -> np.ndarray:
    """bits: one column per signal bit, in signal_bits order."""
    length = bits.shape[1]
    value = np.zeros(len(bits), dtype=np.uint64)
    for i in range(length):
        # Intel lists bits from the lowest; Motorola from the highest.
        shift = i if signal.byte_order == "little_endian" else length - 1 - i
        value |= bits[:, i].astype(np.uint64) << np.uint64(shift)
    if signal.is_float:
        if length == 32:
            with np.errstate(invalid="ignore"):  # Bits that aren't a number decode as NaN.
                return value.astype(np.uint32).view(np.float32).astype(float)
        return value.view(np.float64)
    if signal.is_signed:
        signed = value.view(np.int64)
        if length < 64:
            sign = (value >> np.uint64(length - 1)) & np.uint64(1)
            signed = signed - (sign.astype(np.int64) << np.int64(length))
        return signed.astype(float)
    return value.astype(float)
