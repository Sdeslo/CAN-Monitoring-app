"""The editable properties of messages and signals: how each is shown, read back and stored.

parse() raises ValueError with a message for the user when the text can't be stored at all.
Values that can be stored but look wrong are reported by checks.py instead, so that files made
elsewhere still open and can be fixed.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from cantools.database.can import Message, Signal

MAX_CAN_ID = 0x1FFF_FFFF
MESSAGE_LENGTHS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)
MAX_SIGNAL_BITS = 64
NAME_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
NO_SENDER = "(none)"
INTEL = "Intel"
MOTOROLA = "Motorola"
UNSIGNED, SIGNED, FLOAT = "Unsigned", "Signed", "Float"


@dataclass(frozen=True)
class Field:
    key: str
    header: str
    get: Callable[[Any], Any]
    set: Callable[[Any, Any], None]
    format: Callable[[Any], str] = str
    parse: Callable[[str], Any] = str
    choices: tuple[str, ...] = ()
    """When set, the value is one of these texts."""
    is_flag: bool = False
    opens_dialog: bool = False
    allows_typing: bool = False
    """With choices: other values may be typed too."""
    hint: str = ""


def parse_name(text: str) -> str:
    text = text.strip()
    if not NAME_PATTERN.fullmatch(text):
        raise ValueError("A name holds letters, digits and _, and doesn't start with a digit.")
    return text


def parse_names(text: str) -> list[str]:
    return [parse_name(part) for part in text.split(",") if part.strip()]


def format_names(names: list[str] | None) -> str:
    return ", ".join(names or [])


def format_sender(names: list[str]) -> str:
    return format_names(names) or NO_SENDER


def parse_integer(low: int, high: int, base: int = 10) -> Callable[[str], int]:
    def parse(text: str) -> int:
        try:
            value = int(text.strip(), base)
        except ValueError:
            kind = "a hexadecimal number" if base == 16 else "a whole number"
            raise ValueError(f'"{text.strip()}" is not {kind}.') from None
        if not low <= value <= high:
            shown = f"{low:X} to {high:X}" if base == 16 else f"{low} to {high}"
            raise ValueError(f"Must be from {shown}.")
        return value

    return parse


def parse_number(text: str) -> float:
    try:
        value = float(text.strip().replace(",", "."))
    except ValueError:
        raise ValueError(f'"{text.strip()}" is not a number.') from None
    return int(value) if value.is_integer() else value


def parse_optional(parse: Callable[[str], Any]) -> Callable[[str], Any]:
    return lambda text: parse(text) if text.strip() else None


def format_number(value: float | None) -> str:
    return "" if value is None else f"{value:.15g}"


def parse_length(text: str) -> int:
    value = parse_integer(0, 64)(text)
    if value not in MESSAGE_LENGTHS:
        raise ValueError("CAN FD allows 0 to 8, 12, 16, 20, 24, 32, 48 or 64 bytes.")
    return value


def parse_scale(text: str) -> float:
    value = parse_number(text)
    if value == 0:
        raise ValueError("The factor can't be 0.")
    return value


def parse_unit(text: str) -> str:
    return text.strip()


def format_id(message: Message) -> str:
    return f"{message.frame_id:08X}" if message.is_extended_frame else f"{message.frame_id:03X}"


def get_value_type(signal: Signal) -> str:
    if signal.is_float:
        return FLOAT
    return SIGNED if signal.is_signed else UNSIGNED


def set_value_type(signal: Signal, value: str) -> None:
    signal.is_float = value == FLOAT
    signal.is_signed = value != UNSIGNED


def set_attribute(name: str) -> Callable[[Any, Any], None]:
    return lambda item, value: setattr(item, name, value)


def field(key: str, header: str, **options) -> Field:
    options.setdefault("get", lambda item: getattr(item, key))
    options.setdefault("set", set_attribute(key))
    return Field(key, header, **options)


MESSAGE_FIELDS = (
    field("name", "Name", parse=parse_name),
    field(
        "frame_id",
        "ID (hex)",
        parse=parse_integer(0, MAX_CAN_ID, base=16),
        format=lambda _: "",  # shown by format_id, which needs the whole message
    ),
    field("is_extended_frame", "Ext", is_flag=True, hint="29-bit ID"),
    field("is_fd", "FD", is_flag=True, hint="CAN FD frame"),
    field("length", "Bytes", parse=parse_length),
    field(
        "senders",
        "Sender",
        # Copied: cantools hands out its own list, which undo must not see change.
        get=lambda message: list(message.senders),
        set=lambda message, value: message.senders.__setitem__(slice(None), value),
        parse=lambda text: [] if text == NO_SENDER else parse_names(text),
        format=format_sender,
        hint="Choose from the nodes. Nodes… edits the list.",
    ),
    field(
        "cycle_time",
        "Cycle (ms)",
        parse=parse_optional(parse_integer(0, 3_600_000)),
        format=lambda value: "" if value is None else str(value),
    ),
)


def value_names_from_rows(rows: list[tuple[str, str]]) -> dict[int, str]:
    """Reads (description, value) rows as typed in the value table. Empty rows are skipped."""
    names: dict[int, str] = {}
    for number, (description, value_text) in enumerate(rows, start=1):
        description, value_text = description.strip(), value_text.strip()
        if not description and not value_text:
            continue
        if not description:
            raise ValueError(f"Row {number}: the description is empty.")
        try:
            value = int(value_text, 0)
        except ValueError:
            raise ValueError(f'Row {number}: "{value_text}" is not a whole number.') from None
        if value in names:
            raise ValueError(f"Row {number}: the value {value} is already described.")
        names[value] = description
    return names


def physical_value_names(signal: Signal) -> dict[float, str]:
    """A DBC file names the values before the factor and the offset."""
    choices = (signal.choices or {}).items()
    return {int(k) * signal.scale + signal.offset: str(v) for k, v in choices}


def format_value_names(names: dict[int, str]) -> str:
    return ", ".join(f"{name}={value}" for value, name in sorted(names.items()))


VALUE_NAMES = field(
    "choices",
    "Values",
    get=lambda signal: {value: str(name) for value, name in (signal.choices or {}).items()},
    set=lambda signal, value: setattr(signal, "choices", value or None),
    format=format_value_names,
    opens_dialog=True,
    hint="Names for raw values. Double-click to edit.",
)


MODE_SIGNAL = "Signal"
MODE_MULTIPLEXER = "Multiplexer"
# (is the multiplexer, values it is present for or None, name of its multiplexer or None)
type Mode = tuple[bool, tuple[int, ...] | None, str | None]


def get_mode(signal: Signal) -> Mode:
    ids = tuple(signal.multiplexer_ids) if signal.multiplexer_ids else None
    return (signal.is_multiplexer, ids, signal.multiplexer_signal if ids else None)


def set_mode(signal: Signal, mode: Mode) -> None:
    signal.is_multiplexer, ids, signal.multiplexer_signal = mode
    signal.multiplexer_ids = list(ids) if ids else None


def format_mode(mode: Mode) -> str:
    is_multiplexer, ids, _ = mode
    selected = "m=" + ",".join(str(value) for value in ids) if ids else ""
    if is_multiplexer:
        return f"{MODE_MULTIPLEXER} {selected}".strip()
    return selected or MODE_SIGNAL


def parse_mode(text: str) -> str | tuple[int, ...]:
    """MODE_SIGNAL, MODE_MULTIPLEXER, or the multiplexer values a signal is present for."""
    text = text.strip()
    for choice in (MODE_SIGNAL, MODE_MULTIPLEXER):
        if text.lower() == choice.lower():
            return choice
    values_text = text[1:].lstrip("=") if text[:1].lower() == "m" else ""
    try:
        values = tuple(int(part, 0) for part in values_text.split(","))
    except ValueError:
        raise ValueError(
            'Choose Signal, Multiplexer, or m= and a value, for example "m=2".'
        ) from None
    if any(value < 0 for value in values):
        raise ValueError("Multiplexer values start at 0.")
    return tuple(sorted(set(values)))


MODE = field(
    "mode",
    "Mode",
    get=get_mode,
    set=set_mode,
    parse=parse_mode,
    format=format_mode,
    choices=(MODE_SIGNAL, MODE_MULTIPLEXER),
    allows_typing=True,
    hint="Signal: always present. Multiplexer: selects which m= signals the frame holds. "
    "m=2: present when the multiplexer holds 2.",
)


SIGNAL_FIELDS = (
    field("name", "Name", parse=parse_name),
    field("start", "Start bit", parse=parse_integer(0, 511)),
    field("length", "Bits", parse=parse_integer(1, MAX_SIGNAL_BITS)),
    field(
        "byte_order",
        "Byte order",
        get=lambda signal: INTEL if signal.byte_order == "little_endian" else MOTOROLA,
        set=lambda signal, value: setattr(
            signal, "byte_order", "little_endian" if value == INTEL else "big_endian"
        ),
        choices=(INTEL, MOTOROLA),
        hint="Intel: little endian. Motorola: big endian, the start bit is the most significant.",
    ),
    field(
        "value_type",
        "Type",
        get=get_value_type,
        set=set_value_type,
        choices=(UNSIGNED, SIGNED, FLOAT),
        hint="Float is an IEEE number of 32 or 64 bits.",
    ),
    field("scale", "Factor", parse=parse_scale, format=format_number),
    field("offset", "Offset", parse=parse_number, format=format_number),
    field("minimum", "Min", parse=parse_optional(parse_number), format=format_number),
    field("maximum", "Max", parse=parse_optional(parse_number), format=format_number),
    field(
        "unit",
        "Unit",
        parse=parse_unit,
        get=lambda signal: signal.unit or "",
        set=lambda signal, value: setattr(signal, "unit", value or None),
    ),
    VALUE_NAMES,
    MODE,
)

COMMENT = field(
    "comment",
    "Comment",
    get=lambda item: item.comment or "",
    set=lambda item, value: setattr(item, "comment", value or None),
)
