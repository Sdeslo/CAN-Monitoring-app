from pathlib import Path

import numpy as np
from asammdf import MDF, Signal

LOG_DTYPE = np.dtype(
    [
        ("CAN_DataFrame.BusChannel", "u1"),
        ("CAN_DataFrame.ID", "<u4"),
        ("CAN_DataFrame.IDE", "u1"),
        ("CAN_DataFrame.DLC", "u1"),
        ("CAN_DataFrame.DataLength", "u1"),
        ("CAN_DataFrame.DataBytes", "u1", (64,)),
    ]
)


def write_can_log(
    path: Path,
    frames: list[tuple[float, int, bool, bytes]],
    decoded: dict[str, tuple] | None = None,
) -> Path:
    """A made-up MF4 log laid out like a CAN logger's (ASAM bus logging): frames are
    (time, ID, is extended, data). decoded adds channels that are already signals:
    name: (times, values, unit) or (times, values, unit, {value: name})."""
    records = np.zeros(len(frames), dtype=LOG_DTYPE)
    for row, (_, frame_id, is_extended, data) in zip(records, frames, strict=True):
        row["CAN_DataFrame.ID"] = frame_id | (0x8000_0000 if is_extended else 0)
        row["CAN_DataFrame.IDE"] = is_extended
        row["CAN_DataFrame.DataLength"] = len(data)
        row["CAN_DataFrame.DLC"] = min(len(data), 8) if len(data) <= 8 else 15
        row["CAN_DataFrame.DataBytes"][: len(data)] = list(data)
    mdf = MDF(version="4.10")
    if frames:
        times = np.array([frame[0] for frame in frames])
        mdf.append([Signal(records, times, name="CAN_DataFrame")], acq_name="CAN1")
    for name, (times, values, unit, *table) in (decoded or {}).items():
        conversion = None
        if table:
            conversion = {"default": b""}
            for i, (value, text) in enumerate(table[0].items()):
                conversion |= {f"val_{i}": value, f"text_{i}": text.encode()}
        signal = Signal(values, times, name=name, unit=unit, conversion=conversion)
        mdf.append([signal], acq_name="Decoded")
    mdf.save(path, overwrite=True)
    mdf.close()
    return path
