"""The Send tab's messages, replay, faults and checks, as a JSON file."""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from can_monitor.core.checks import COMPARISONS, Goal
from can_monitor.core.frame import Frame
from can_monitor.database.fields import MAX_CAN_ID, MESSAGE_LENGTHS

SUFFIX = ".cansetup"
VERSION = 1
MAX_STANDARD_ID = 0x7FF
MAX_CLASSIC_BYTES = 8
MAX_PERIOD_MS = 3_600_000
MAX_EVERY = 1_000_000
MAX_DURATION_MS = 3_600_000
MAX_WINDOW_MS = 600_000


@dataclass(frozen=True)
class SavedMessage:
    frame: Frame
    period_ms: int
    is_random: bool = False


@dataclass(frozen=True)
class SavedReplay:
    path: Path
    channel: str
    left_out: tuple[tuple[int, bool], ...]
    """(ID, is extended) of the messages not to send."""
    start: str
    end: str
    """As typed: checked when the replay starts."""
    speed: float
    is_looping: bool


@dataclass(frozen=True)
class SavedFault:
    can_id: int
    is_extended: bool
    checksum: str | int | None
    """The name of a signal, or the place of a byte. None drops the frames."""
    every: int
    duration_ms: int | None


@dataclass(frozen=True)
class SavedCheck:
    fault: int
    """Its place in the list of faults."""
    can_id: int
    is_extended: bool
    signal: str
    goal: Goal
    comparison: str
    target: str
    window_ms: int


@dataclass(frozen=True)
class SendSetup:
    database: Path | None = None
    messages: list[SavedMessage] = field(default_factory=list)
    replay: SavedReplay | None = None
    faults: list[SavedFault] = field(default_factory=list)
    checks: list[SavedCheck] = field(default_factory=list)


def write_setup(path: Path, setup: SendSetup) -> None:
    """Raises ValueError with a message for the user."""
    folder = path.resolve().parent
    replay = setup.replay
    content = {
        "version": VERSION,
        "database": _to_text(setup.database, folder),
        "messages": [
            {
                **_id_fields(m.frame.can_id, m.frame.is_extended),
                "data": m.frame.data.hex(" ").upper(),
                "fd": m.frame.is_fd,
                "bit_rate_switch": m.frame.has_bit_rate_switch,
                "period_ms": m.period_ms,
                "random": m.is_random,
            }
            for m in setup.messages
        ],
        "replay": replay
        and {
            "log": _to_text(replay.path, folder),
            "channel": replay.channel,
            "left_out": [_id_fields(*key) for key in replay.left_out],
            "from": replay.start,
            "to": replay.end,
            "speed": replay.speed,
            "loop": replay.is_looping,
        },
        "faults": [
            {
                **_id_fields(fault.can_id, fault.is_extended),
                "checksum": fault.checksum,
                "every": fault.every,
                "duration_ms": fault.duration_ms,
            }
            for fault in setup.faults
        ],
        "checks": [
            {
                "fault": check.fault,
                **_id_fields(check.can_id, check.is_extended),
                "signal": check.signal,
                "goal": check.goal.name.lower(),
                "comparison": check.comparison,
                "value": check.target,
                "window_ms": check.window_ms,
            }
            for check in setup.checks
        ],
    }
    # Written beside the target first, so that a failure never leaves half a file.
    temporary = path.with_name(path.name + ".saving")
    try:
        temporary.write_text(json.dumps(content, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)
    except OSError as error:
        raise ValueError(f"{path.name} can't be written: {error.strerror or error}.") from error


def read_setup(path: Path) -> SendSetup:
    """Raises ValueError with a message for the user. The files it names may be missing."""
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ValueError(f"{path.name} can't be read: {error.strerror or error}.") from error
    except (ValueError, RecursionError):
        raise ValueError(f"{path.name} isn't a setup file.") from None
    if not isinstance(content, dict) or type(content.get("version")) is not int:
        raise ValueError(f"{path.name} isn't a setup file.")
    if content["version"] > VERSION:
        raise ValueError(f"{path.name} was made by a newer version of this app.")
    try:
        return _parse(content, path.resolve().parent)
    except (KeyError, TypeError, ValueError) as error:
        reason = f"{error} is missing" if isinstance(error, KeyError) else error
        raise ValueError(f"{path.name} is damaged: {reason}.") from error


def _parse(content: dict, folder: Path) -> SendSetup:
    database, replay = content.get("database"), content.get("replay")
    faults = [
        SavedFault(
            *_can_id(item),
            _checksum(item.get("checksum")),
            _integer(item, "every", 1, MAX_EVERY),
            _duration_ms(item),
        )
        for item in _items(content, "faults")
    ]
    return SendSetup(
        None if database is None else folder / _text(content, "database"),
        [_message(item) for item in _items(content, "messages")],
        None if replay is None else _replay(replay, folder),
        faults,
        [
            SavedCheck(
                _integer(item, "fault", 0, len(faults) - 1),
                *_can_id(item),
                _text(item, "signal"),
                _choice(item, "goal", {goal.name.lower(): goal for goal in Goal}),
                _choice(item, "comparison", {name: name for name in COMPARISONS}),
                _text(item, "value"),
                _integer(item, "window_ms", 1, MAX_WINDOW_MS),
            )
            for item in _items(content, "checks")
        ],
    )


def _message(item: dict) -> SavedMessage:
    can_id, is_extended = _can_id(item)
    data, is_fd = bytes.fromhex(_text(item, "data")), _flag(item, "fd")
    if len(data) not in MESSAGE_LENGTHS or (not is_fd and len(data) > MAX_CLASSIC_BYTES):
        raise ValueError(f"a message has {len(data)} bytes")
    frame = Frame(
        0.0,
        can_id,
        data,
        len(data),
        is_extended,
        is_fd=is_fd,
        has_bit_rate_switch=is_fd and _flag(item, "bit_rate_switch"),
    )
    period_ms = _integer(item, "period_ms", 1, MAX_PERIOD_MS)
    return SavedMessage(frame, period_ms, _flag(item, "random"))


def _replay(item: dict, folder: Path) -> SavedReplay:
    speed = item["speed"]
    if type(speed) not in (int, float) or not 0 < speed < 1000:
        raise ValueError(f"speed can't be {speed!r}")
    return SavedReplay(
        folder / _text(item, "log"),
        _text(item, "channel"),
        tuple(_can_id(key) for key in _items(item, "left_out")),
        _text(item, "from"),
        _text(item, "to"),
        float(speed),
        _flag(item, "loop"),
    )


def _to_text(path: Path | None, folder: Path) -> str | None:
    """From the setup's folder when the file is in it, so that the folder can be moved or shared."""
    if path is None:
        return None
    path = path.resolve()
    if path.is_relative_to(folder):
        path = path.relative_to(folder)
    return path.as_posix()


def _id_fields(can_id: int, is_extended: bool) -> dict:
    return {"id": f"{can_id:X}", "extended": is_extended}


def _can_id(item: dict) -> tuple[int, bool]:
    can_id, is_extended = int(_text(item, "id"), 16), _flag(item, "extended")
    if not 0 <= can_id <= (MAX_CAN_ID if is_extended else MAX_STANDARD_ID):
        raise ValueError(f"id can't be {item['id']}")
    return can_id, is_extended


def _duration_ms(item: dict) -> int | None:
    if item.get("duration_ms") is None:
        return None
    return _integer(item, "duration_ms", 1, MAX_DURATION_MS)


def _checksum(value: Any) -> str | int | None:
    if value is None or type(value) is str:
        return value
    if type(value) is not int or not 0 <= value < MESSAGE_LENGTHS[-1]:
        raise ValueError(f"checksum can't be {value!r}")
    return value


def _items(item: dict, key: str) -> list[dict]:
    items = item.get(key, [])
    if not isinstance(items, list) or not all(isinstance(one, dict) for one in items):
        raise ValueError(f"{key} isn't a list")
    return items


def _text(item: dict, key: str) -> str:
    if not isinstance(item[key], str):
        raise ValueError(f"{key} can't be {item[key]!r}")
    return item[key]


def _flag(item: dict, key: str) -> bool:
    if not isinstance(item[key], bool):
        raise ValueError(f"{key} can't be {item[key]!r}")
    return item[key]


def _integer(item: dict, key: str, low: int, high: int) -> int:
    value = item[key]
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{key} can't be {value!r}")
    return value


def _choice(item: dict, key: str, choices: dict[str, Any]) -> Any:
    if (name := _text(item, key)) not in choices:
        raise ValueError(f"{key} can't be {name!r}")
    return choices[name]
