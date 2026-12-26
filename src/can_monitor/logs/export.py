"""Saves a recording as a log file: raw frames, or signals decoded with a DBC database."""

import csv
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import can
import numpy as np
from asammdf import MDF, Signal, Source
from can.io import ASCWriter, BLFWriter
from cantools.database import Database

from can_monitor.core.frame import Frame
from can_monitor.core.recording import Recording
from can_monitor.database.live import LiveDecoder
from can_monitor.logs.mdf_log import FD_LENGTHS, MAX_BYTES, Frames, Trace, decode

CHUNK_FRAMES = 50_000
MDF_VERSION = "4.10"
MDF_COMPRESSION = 1
# Whole numbers up to this many bits survive the way through a float.
FLOAT_EXACT_BITS = 53
CAN_BUS = Source("CAN1", "CAN1", "", Source.SOURCE_BUS, Source.BUS_TYPE_CAN)

# ASAM MDF names for bus logging, which other tools look for.
_COMMON = [("BusChannel", "u1"), ("ID", "<u4"), ("IDE", "u1"), ("DLC", "u1"), ("DataLength", "u1")]
_DIRECTION = [("Dir", "u1")]  # 0 received, 1 sent
_DATA = [("DataBytes", "u1", (MAX_BYTES,)), ("EDL", "u1"), ("BRS", "u1")]


def _event_dtype(name: str, fields: list[tuple]) -> np.dtype:
    return np.dtype([(f"{name}.{field}", *kind) for field, *kind in fields])


DATA_DTYPE = _event_dtype("CAN_DataFrame", _COMMON + _DIRECTION + _DATA)
REMOTE_DTYPE = _event_dtype("CAN_RemoteFrame", _COMMON + _DIRECTION)


class ExportError(Exception):
    """The message is shown to the user."""


class ExportCancelled(Exception):
    pass


@dataclass
class Export:
    """What a writer needs. Iterating reports the progress and ends when cancelled."""

    recording: Recording
    path: Path
    database: Database
    decoder: LiveDecoder
    progress: Callable[[float], None]
    is_cancelled: Callable[[], bool]
    left_out_count: int = 0
    """Frames that decoding gives nothing for."""

    def chunks(self) -> Iterator[list[Frame]]:
        done = 0
        for chunk in self.recording.chunks(CHUNK_FRAMES):
            if self.is_cancelled():
                raise ExportCancelled
            yield chunk
            done += len(chunk)
            self.progress(done / self.recording.frame_count)


def _write_raw_mf4(export: Export) -> None:
    mdf = MDF(version=MDF_VERSION)
    try:
        clock = _MdfClock(mdf)
        groups: dict[str, int] = {}
        for frames in export.chunks():
            times = clock.times(frames)
            is_remote = np.array([frame.is_remote for frame in frames])
            for name, dtype, rows in (
                ("CAN_DataFrame", DATA_DTYPE, np.flatnonzero(~is_remote)),
                ("CAN_RemoteFrame", REMOTE_DTYPE, np.flatnonzero(is_remote)),
            ):
                if rows.size:
                    records = _records(name, dtype, [frames[i] for i in rows])
                    signal = Signal(records, times[rows], name=name, source=CAN_BUS)
                    _append(mdf, groups, name, signal, "CAN1")
        mdf.save(export.path, overwrite=True, compression=MDF_COMPRESSION)
    finally:
        mdf.close()


def _records(name: str, dtype: np.dtype, frames: list[Frame]) -> np.ndarray:
    records = np.zeros(len(frames), dtype=dtype)
    records[f"{name}.BusChannel"] = 1
    records[f"{name}.ID"] = [frame.can_id for frame in frames]
    records[f"{name}.IDE"] = [frame.is_extended for frame in frames]
    records[f"{name}.DLC"] = [FD_LENGTHS.index(frame.length) for frame in frames]
    records[f"{name}.DataLength"] = [len(frame.data) for frame in frames]
    records[f"{name}.Dir"] = [frame.is_sent for frame in frames]
    if dtype is DATA_DTYPE:
        records[f"{name}.DataBytes"] = _data_rows(frames)
        records[f"{name}.EDL"] = [frame.is_fd for frame in frames]
        records[f"{name}.BRS"] = [frame.has_bit_rate_switch for frame in frames]
    return records


def _data_rows(frames: list[Frame]) -> np.ndarray:
    joined = b"".join(frame.data.ljust(MAX_BYTES, b"\0") for frame in frames)
    return np.frombuffer(joined, dtype=np.uint8).reshape(-1, MAX_BYTES)


def _write_decoded_mf4(export: Export) -> None:
    whole_numbers = {
        (message.name, signal.name)
        for message in export.database.messages
        for signal in message.signals
        if not signal.is_float
        and signal.length < FLOAT_EXACT_BITS
        and float(signal.scale).is_integer()
        and float(signal.offset).is_integer()
    }
    mdf = MDF(version=MDF_VERSION)
    try:
        clock = _MdfClock(mdf)
        groups: dict[tuple[str, str], int] = {}
        for frames in export.chunks():
            times = clock.times(frames)
            rows = [i for i, frame in enumerate(frames) if not frame.is_remote]
            data_frames = [frames[i] for i in rows]
            if data_frames:
                decoded = decode(
                    Frames(
                        times[rows],
                        np.array([frame.can_id for frame in data_frames], dtype=np.uint32),
                        np.array([frame.is_extended for frame in data_frames]),
                        np.array([frame.length for frame in data_frames], dtype=np.uint8),
                        _data_rows(data_frames),
                    ),
                    export.database,
                )
                for trace in decoded.traces:
                    key = (trace.source, trace.name)
                    if len(trace.values):
                        signal = _mdf_signal(trace, key in whole_numbers)
                        _append(mdf, groups, key, signal, trace.source)
                export.left_out_count += len(data_frames) - decoded.decoded_count
            export.left_out_count += len(frames) - len(data_frames)
        if not groups:
            raise ExportError("Nothing to save: the DBC file has no message for these frames.")
        mdf.save(export.path, overwrite=True, compression=MDF_COMPRESSION)
    finally:
        mdf.close()


def _mdf_signal(trace: Trace, is_whole: bool) -> Signal:
    values, conversion = trace.values, None
    if is_whole:
        values = values.astype(np.int64)
        if trace.value_names:
            conversion = {"default": b""}
            for i, (value, text) in enumerate(trace.value_names.items()):
                conversion |= {f"val_{i}": value, f"text_{i}": text.encode()}
    return Signal(values, trace.timestamps, name=trace.name, unit=trace.unit, conversion=conversion)


class _MdfClock:
    """Seconds since the first frame, which gives the file its start time. Never back in time,
    which MDF forbids: the PC's clock can be set while recording."""

    def __init__(self, mdf: MDF) -> None:
        self._mdf = mdf
        self._start_s: float | None = None
        self._latest_s = 0.0

    def times(self, frames: list[Frame]) -> np.ndarray:
        if self._start_s is None:
            self._start_s = frames[0].time_s
            self._mdf.header.start_time = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(
                seconds=self._start_s
            )
        times = np.array([frame.time_s for frame in frames]) - self._start_s
        times = np.maximum.accumulate(np.maximum(times, self._latest_s))
        self._latest_s = times[-1]
        return times


def _append(mdf: MDF, groups: dict, key: object, signal: Signal, group_name: str) -> None:
    """Adds to the group already made for this key, or makes it."""
    if key in groups:
        mdf.extend(groups[key], [(signal.timestamps, None), (signal.samples, None)])
    else:
        groups[key] = mdf.append([signal], acq_name=group_name, acq_source=signal.source)


def _write_raw_csv(export: Export) -> None:
    with export.path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(("Time (s)", "ID (hex)", "ID bits", "Type", "Direction", "Length", "Data"))
        start_s = None
        for frames in export.chunks():
            start_s = frames[0].time_s if start_s is None else start_s
            writer.writerows(
                (
                    f"{frame.time_s - start_s:.6f}",
                    f"{frame.can_id:08X}" if frame.is_extended else f"{frame.can_id:03X}",
                    29 if frame.is_extended else 11,
                    _type_name(frame),
                    "Tx" if frame.is_sent else "Rx",
                    frame.length,
                    frame.data.hex(" ").upper(),
                )
                for frame in frames
            )


def _type_name(frame: Frame) -> str:
    if frame.is_remote:
        return "Remote"
    if frame.is_fd:
        return "FD BRS" if frame.has_bit_rate_switch else "FD"
    return "CAN"


def _write_decoded_csv(export: Export) -> None:
    """One row per frame and one column per signal, empty where the frame doesn't have it."""
    ids = {
        (f.can_id, f.is_extended): f
        for frames in export.recording.chunks(CHUNK_FRAMES)
        for f in frames
    }
    columns: dict[tuple[int, bool, str], int] = {}
    titles = []
    for (can_id, is_extended), frame in sorted(ids.items(), key=lambda item: item[0][::-1]):
        message = export.decoder.message_name(frame)
        for name in export.decoder.signal_names(frame):
            columns[can_id, is_extended, name] = len(columns)
            unit = export.decoder.unit(frame, name)
            titles.append(f"{message}.{name} ({unit})" if unit else f"{message}.{name}")
    if not columns:
        raise ExportError("Nothing to save: the DBC file has no message for these frames.")
    with export.path.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(("Time (s)", "Message", "Direction", *titles))
        start_s = None
        for frames in export.chunks():
            start_s = frames[0].time_s if start_s is None else start_s
            for frame in frames:
                values = export.decoder.physical_values(frame)
                if not values:
                    export.left_out_count += 1
                    continue
                cells = [""] * len(columns)
                for name, value in values.items():
                    cells[columns[frame.can_id, frame.is_extended, name]] = f"{value:.12g}"
                writer.writerow(
                    (
                        f"{frame.time_s - start_s:.6f}",
                        export.decoder.message_name(frame),
                        "Tx" if frame.is_sent else "Rx",
                        *cells,
                    )
                )


def _write_with_python_can(writer_class: type, export: Export) -> None:
    with writer_class(str(export.path)) as writer:
        for frames in export.chunks():
            for frame in frames:
                writer.on_message_received(
                    can.Message(
                        timestamp=frame.time_s,
                        arbitration_id=frame.can_id,
                        is_extended_id=frame.is_extended,
                        is_remote_frame=frame.is_remote,
                        is_fd=frame.is_fd,
                        bitrate_switch=frame.has_bit_rate_switch,
                        is_rx=not frame.is_sent,
                        dlc=frame.length,
                        data=None if frame.is_remote else frame.data,
                    )
                )


@dataclass(frozen=True)
class LogFormat:
    label: str
    suffix: str
    is_decoded: bool
    write: Callable[[Export], None]


FORMATS = (
    LogFormat("MF4, raw frames", ".mf4", False, _write_raw_mf4),
    LogFormat("MF4, decoded signals", ".mf4", True, _write_decoded_mf4),
    LogFormat("CSV, raw frames", ".csv", False, _write_raw_csv),
    LogFormat("CSV, decoded signals", ".csv", True, _write_decoded_csv),
    LogFormat(
        "Vector ASC, raw frames", ".asc", False, lambda e: _write_with_python_can(ASCWriter, e)
    ),
    LogFormat(
        "Vector BLF, raw frames", ".blf", False, lambda e: _write_with_python_can(BLFWriter, e)
    ),
)


def save(log_format: LogFormat, export: Export) -> None:
    """Replaces the file only once the new one is complete. Raises ExportError or
    ExportCancelled."""
    path = export.path
    export.path = path.with_name(f"{path.stem}.partial{log_format.suffix}")
    try:
        log_format.write(export)
        os.replace(export.path, path)
    except OSError as error:
        raise ExportError(f"{path.name} can't be written: {error.strerror or error}.") from error
    finally:
        export.path.unlink(missing_ok=True)
        export.path = path
