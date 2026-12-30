"""Reads the raw CAN frames of a log, to replay them."""

import logging
from array import array
from collections.abc import Callable
from pathlib import Path

import can
import numpy as np

from can_monitor.core.recording import BIT_RATE_SWITCH, EXTENDED, FD, REMOTE, SENT
from can_monitor.core.replay import LoggedFrames
from can_monitor.logs.mdf_log import FD_LENGTHS, MAX_BYTES, BusFrames, LogFile

logger = logging.getLogger(__name__)
MDF_SUFFIXES = (".mf4", ".mdf")
SUFFIXES = (*MDF_SUFFIXES, ".asc", ".blf")
CANCEL_CHECK_FRAMES = 1_000


class ReadCancelled(Exception):
    pass


def read_can_log(path: Path, is_cancelled: Callable[[], bool] = lambda: False) -> LoggedFrames:
    """Error frames are left out: they can't be sent. Raises ValueError with a message for the
    user, or ReadCancelled."""
    if path.suffix.lower() in MDF_SUFFIXES:
        frames = _read_mdf(path)
    elif path.suffix.lower() in SUFFIXES:
        frames = _read_with_python_can(path, is_cancelled)
    else:
        raise ValueError(f"{path.name} isn't an MF4, MDF, ASC or BLF file.")
    if is_cancelled():
        raise ReadCancelled
    if frames is None or not len(frames):
        raise ValueError(
            f"{path.name} has no raw CAN frames to send. A log that only holds decoded signals "
            "can't be replayed."
        )
    return frames


def _read_mdf(path: Path) -> LoggedFrames | None:
    log = LogFile(path)
    try:
        groups = log.bus_frames()
    except Exception as error:
        logger.exception("Reading the CAN frames of %s failed.", path)
        raise ValueError(f"The CAN frames of {path.name} can't be read: {error}") from error
    finally:
        log.close()
    if not groups:
        return None
    joined = BusFrames(*(np.concatenate(parts) for parts in zip(*groups, strict=True)))
    sizes = np.where(joined.is_remote, 0, joined.lengths)
    channels, indexes = np.unique(joined.channels, return_inverse=True)
    return _in_time_order(
        joined.timestamps,
        joined.ids,
        joined.lengths,
        joined.is_extended * EXTENDED
        | joined.is_remote * REMOTE
        | joined.is_fd * FD
        | joined.has_bit_rate_switch * BIT_RATE_SWITCH
        | joined.is_sent * SENT,
        indexes,
        [f"Channel {channel}" for channel in channels],
        sizes,
        joined.data[np.arange(MAX_BYTES) < sizes[:, None]].tobytes(),
    )


def _read_with_python_can(path: Path, is_cancelled: Callable[[], bool]) -> LoggedFrames:
    times, ids = array("d"), array("I")
    lengths, flags, sizes, channels = (array("B") for _ in range(4))
    data, channel_names = bytearray(), {}
    try:
        with can.LogReader(path) as reader:
            for count, message in enumerate(reader):
                if count % CANCEL_CHECK_FRAMES == 0 and is_cancelled():
                    raise ReadCancelled
                if message.is_error_frame or message.dlc not in FD_LENGTHS:
                    continue
                payload = b"" if message.is_remote_frame else bytes(message.data)
                # A log can hold less data than it announces.
                payload = payload[: message.dlc].ljust(
                    0 if message.is_remote_frame else message.dlc, b"\0"
                )
                times.append(message.timestamp)
                ids.append(message.arbitration_id)
                lengths.append(message.dlc)
                flags.append(
                    message.is_extended_id * EXTENDED
                    | message.is_remote_frame * REMOTE
                    | message.is_fd * FD
                    | message.bitrate_switch * BIT_RATE_SWITCH
                    | (not message.is_rx) * SENT
                )
                sizes.append(len(payload))
                channels.append(channel_names.setdefault(message.channel, len(channel_names)))
                data += payload
    except ReadCancelled:
        raise
    except Exception as error:
        raise ValueError(f"{path.name} isn't a readable log: {error}") from error
    # In order of number, not of who spoke first.
    ordered = sorted(channel_names, key=lambda name: (isinstance(name, str), name or 0))
    places = np.array([ordered.index(name) for name in channel_names], dtype=np.uint8)
    return _in_time_order(
        np.array(times),
        np.array(ids, dtype=np.uint32),
        np.array(lengths, dtype=np.uint8),
        np.array(flags, dtype=np.uint8),
        places[np.array(channels, dtype=np.uint8)],
        [_channel_name(channel) for channel in ordered],
        np.array(sizes, dtype=np.uint8),
        bytes(data),
    )


def _channel_name(channel: int | str | None) -> str:
    # python-can counts from 0; the tools that write these files count from 1.
    return f"Channel {channel + 1 if isinstance(channel, int) else channel or 1}"


def _in_time_order(
    times: np.ndarray,
    ids: np.ndarray,
    lengths: np.ndarray,
    flags: np.ndarray,
    channels: np.ndarray,
    channel_names: list[str],
    sizes: np.ndarray,
    data: bytes,
) -> LoggedFrames:
    order = np.argsort(times, kind="stable")
    offsets = np.cumsum(sizes, dtype=np.int64) - sizes
    times = times[order]
    return LoggedFrames(
        times - times[0] if len(times) else times,
        ids[order],
        lengths[order],
        flags[order].astype(np.uint8),
        channels[order],
        channel_names,
        offsets[order],
        data,
    )
