"""Turns one frame at a time into text such as "EngineSpeed 2500 rpm", for the monitor, and values
back into bytes, to send.

Not cantools' own decoding, which gives nothing at all for a multiplexer value or a length that
the database doesn't expect.
"""

import math
import struct
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import NamedTuple

from cantools.database.can import Message, Signal

from can_monitor.core.frame import Frame
from can_monitor.database.document import Document
from can_monitor.database.fields import physical_value_names

SEPARATOR = "  ·  "
MAX_DECIMALS = 6
MAX_VALUE_WIDTH = 12
# Numbers with more digits than any signal can hold, which would take forever to compute.
MAX_EXPONENT = 40
DEFAULT_CYCLE_MS = 100
FLOAT_FORMATS = {16: ">e", 32: ">f", 64: ">d"}


class SignalKey(NamedTuple):
    can_id: int
    is_extended: bool
    name: str


class SignalInput(NamedTuple):
    """One signal of a frame to send."""

    name: str
    text: str
    """Its value name if it has one, or else its number."""
    names: list[str]
    unit: str
    range: str
    is_outside: bool
    """Of the range: allowed, because testing a device may need it."""


class MessageTemplate(NamedTuple):
    name: str
    frame: Frame
    """With the start values of the database, or else zeros."""
    cycle_ms: int


def frame_key(frame: Frame) -> tuple[int, bool]:
    return frame.can_id, frame.is_extended


class LiveDecoder:
    """Reads the document as it was when created: make a new one when is_current is false."""

    def __init__(self, document: Document) -> None:
        self._document = document
        self._revision = document.revision
        self._messages: dict[tuple[int, bool], _LiveMessage] = {}
        for message in document.database.messages:
            key = (message.frame_id, message.is_extended_frame)
            self._messages.setdefault(key, _LiveMessage(message))

    def is_current(self, document: Document) -> bool:
        return document is self._document and document.revision == self._revision

    @property
    def is_empty(self) -> bool:
        return not self._messages

    def message_name(self, frame: Frame) -> str:
        message = self._messages.get((frame.can_id, frame.is_extended))
        return message.name if message else ""

    def signal_names(self, frame: Frame) -> list[str]:
        """Every signal of the frame's message, also those this frame doesn't carry."""
        message = self._messages.get((frame.can_id, frame.is_extended))
        return message.signal_names if message else []

    def is_multiplexed(self, frame: Frame) -> bool:
        message = self._messages.get((frame.can_id, frame.is_extended))
        return message is not None and message.is_multiplexed

    def definition(self, key: SignalKey) -> tuple | None:
        """The message's name, then what its signals' values depend on. None without the signal."""
        message = self._messages.get((key.can_id, key.is_extended))
        return message.definition if message and key.name in message.signal_names else None

    def unit_and_names(self, key: SignalKey) -> tuple[str, dict[float, str]]:
        """The names are by physical value."""
        signal = self._messages[key.can_id, key.is_extended].by_name[key.name]
        return signal.unit, signal.physical_names

    def physical_value(self, frame: Frame, name: str) -> float | None:
        """None when the frame doesn't carry the signal."""
        message = self._messages.get(frame_key(frame))
        if message is None or frame.is_remote or name not in message.by_name:
            return None
        return message.physical_value(message.by_name[name], frame.data)

    def physical_values(self, frame: Frame) -> dict[str, float]:
        """Of the signals the frame carries."""
        message = self._messages.get(frame_key(frame))
        if message is None or frame.is_remote:
            return {}
        return {s.name: s.physical(raw) for s, raw in message.raw_values(frame.data)}

    def unit(self, frame: Frame, name: str) -> str:
        return self._messages[frame_key(frame)].by_name[name].unit

    def templates(self) -> list[MessageTemplate]:
        """One per message, to send it."""
        return [message.template for message in self._messages.values()]

    def inputs(self, frame: Frame) -> list[SignalInput]:
        """The signals the frame carries, with their values."""
        message = self._messages.get(frame_key(frame))
        if message is None or frame.is_remote:
            return []
        return [signal.input(raw) for signal, raw in message.raw_values(frame.data)]

    def with_value(self, frame: Frame, name: str, text: str) -> Frame:
        """The frame with one signal changed, to a value name or a number in the signal's unit.
        Raises ValueError with a message for the user."""
        signal = self._messages[frame_key(frame)].by_name[name]
        return frame._replace(data=signal.insert(frame.data, signal.parse(text)))

    def signal_texts(self, frame: Frame) -> list[str]:
        """One per signal in the frame, such as "EngineSpeed 2500 rpm"."""
        return [f"{name} {value}" for name, value in self.signal_values(frame).items()]

    def signal_values(self, frame: Frame, is_aligned: bool = False) -> dict[str, str]:
        """Of the signals in the frame. Values are padded, so that they stay in place on screen
        while they change; is_aligned also lines them up with the message's other signals."""
        message = self._messages.get((frame.can_id, frame.is_extended))
        if message is None or frame.is_remote:
            return {}
        width = message.value_width if is_aligned else 0
        return {s.name: s.text(raw, width) for s, raw in message.raw_values(frame.data)}


class _LiveMessage:
    def __init__(self, message: Message) -> None:
        self.name = message.name
        self._signals = [_LiveSignal(signal) for signal in message.signals]
        self.signal_names = [signal.name for signal in self._signals]
        self.is_multiplexed = any(signal.multiplexer_ids for signal in self._signals)
        self.value_width = max((signal.width for signal in self._signals), default=0)
        self.by_name = {signal.name: signal for signal in self._signals}
        self._message = message
        self.definition = (message.name, *(signal.definition for signal in self._signals))

    @property
    def template(self) -> MessageTemplate:
        message = self._message
        data = bytes(message.length)
        for definition, signal in zip(message.signals, self._signals, strict=True):
            start = definition.raw_initial
            # Not the multiplexed ones, which share their bits.
            if start and not signal.multiplexer_ids and signal.bits_needed <= 8 * len(data):
                data = signal.insert(data, signal.to_raw(start))
        frame = Frame(
            time_s=0.0,
            can_id=message.frame_id,
            data=data,
            length=message.length,
            is_extended=message.is_extended_frame,
            is_fd=message.is_fd,
            has_bit_rate_switch=message.is_fd,
        )
        return MessageTemplate(self.name, frame, message.cycle_time or DEFAULT_CYCLE_MS)

    def raw_values(self, data: bytes) -> list[tuple["_LiveSignal", int]]:
        bits = _bits(data)
        return [(s, s.raw(*bits)) for s in self._signals if self._is_present(s, bits)]

    def physical_value(self, signal: "_LiveSignal", data: bytes) -> float | None:
        bits = _bits(data)
        return signal.physical(signal.raw(*bits)) if self._is_present(signal, bits) else None

    def _is_present(
        self, signal: "_LiveSignal", bits: tuple[int, int, int], depth: int = 0
    ) -> bool:
        if signal.bits_needed > bits[2]:
            return False
        if not signal.multiplexer_ids:
            return True
        multiplexer = self.by_name.get(signal.multiplexer)
        return (
            multiplexer is not None
            and depth < len(self._signals)
            and self._is_present(multiplexer, bits, depth + 1)
            and multiplexer.raw(*bits) in signal.multiplexer_ids
        )


def _bits(data: bytes) -> tuple[int, int, int]:
    """The data as one number in each byte order, and how many bits it has."""
    return int.from_bytes(data, "little"), int.from_bytes(data, "big"), 8 * len(data)


class _LiveSignal:
    def __init__(self, signal: Signal) -> None:
        self.name = signal.name
        self.multiplexer = signal.multiplexer_signal
        self.multiplexer_ids = signal.multiplexer_ids
        self._length = signal.length
        self._is_little = signal.byte_order == "little_endian"
        # Motorola signals start at their highest bit, counted here from the frame's first bit.
        self._start = (
            signal.start if self._is_little else 8 * (signal.start // 8) + 7 - signal.start % 8
        )
        self.bits_needed = self._start + signal.length
        self._is_signed = signal.is_signed
        self._is_float = signal.is_float
        self._scale, self._offset = signal.scale, signal.offset
        self._unit = f" {signal.unit}" if signal.unit else ""
        self._names = {int(k): str(v) for k, v in (signal.choices or {}).items()}
        self._decimals = min(MAX_DECIMALS, max(_decimals(self._scale), _decimals(self._offset)))
        self.width = self._widest()
        self.unit = signal.unit or ""
        self._minimum, self._maximum = signal.minimum, signal.maximum
        # DBC files write "no range" as 0 to 0.
        self._has_range = signal.minimum != signal.maximum and None not in (
            signal.minimum,
            signal.maximum,
        )
        self.physical_names = physical_value_names(signal)
        self.definition = (
            self.name,
            self._start,
            self._length,
            self._is_little,
            self._is_signed,
            self._is_float,
            self._scale,
            self._offset,
            self.unit,
            tuple(self._names.items()),
            self.multiplexer,
            tuple(self.multiplexer_ids or ()),
        )

    def raw(self, little: int, big: int, bit_count: int) -> int:
        """The signal's bits, given the frame's data as one number in each byte order."""
        if self._is_little:
            return little >> self._start & ((1 << self._length) - 1)
        return big >> (bit_count - self.bits_needed) & ((1 << self._length) - 1)

    def insert(self, data: bytes, raw: int) -> bytes:
        """The data with the signal's bits replaced."""
        bit_count = 8 * len(data)
        order = "little" if self._is_little else "big"
        shift = self._start if self._is_little else bit_count - self.bits_needed
        mask = ((1 << self._length) - 1) << shift
        number = int.from_bytes(data, order) & ~mask | raw << shift
        return number.to_bytes(len(data), order)

    def to_raw(self, value: int | float) -> int:
        """The bits of a value from before the factor and the offset."""
        if self._is_float:
            try:
                return int.from_bytes(struct.pack(FLOAT_FORMATS[self._length], value))
            except OverflowError:
                raise ValueError(f"Too large for {self._length} bits.") from None
        value, top = round(value), 1 << self._length
        low, high = (-(top >> 1), (top >> 1) - 1) if self._is_signed else (0, top - 1)
        if not low <= value <= high:
            ends = sorted((low, high), key=lambda end: end * self._scale)
            shown = " to ".join(self._number(end) for end in ends)
            raise ValueError(f"{self.name} can only hold {shown}{self._unit}.")
        return value & (top - 1)

    def parse(self, text: str) -> int:
        text = text.strip()
        for value, name in self._names.items():
            if name.lower() == text.lower():
                return self.to_raw(value)
        try:
            number = Decimal(text.replace(",", "."))
        except InvalidOperation:
            number = Decimal("NaN")
        if not number.is_finite() or abs(number.adjusted()) > MAX_EXPONENT:
            raise ValueError(f'"{text}" is not a value of {self.name}.')
        # Exact, so that 64-bit values keep every digit.
        value = (Fraction(number) - Fraction(str(self._offset))) / Fraction(str(self._scale))
        return self.to_raw(float(value) if self._is_float else value)

    def input(self, raw: int) -> SignalInput:
        value, physical = self._value(raw), self.physical(raw)
        return SignalInput(
            self.name,
            self._names.get(value) or self._number(value),
            list(self._names.values()),
            self.unit,
            f"{self._minimum:g} to {self._maximum:g}" if self._has_range else "",
            self._has_range and not self._minimum <= physical <= self._maximum,
        )

    def text(self, raw: int, min_width: int) -> str:
        width = max(self.width, min_width)
        value = self._value(raw)
        name = self._names.get(value) if self._names else None
        if name is not None:
            return f"{name:>{width}}"
        return f"{self._number(value):>{width}}{self._unit}"

    def physical(self, raw: int) -> float:
        return self._value(raw) * self._scale + self._offset

    def _value(self, raw: int) -> int | float:
        """Before the factor and the offset."""
        if self._is_float:
            return struct.unpack(FLOAT_FORMATS[self._length], raw.to_bytes(self._length // 8))[0]
        if self._is_signed and raw >> (self._length - 1):
            return raw - (1 << self._length)
        return raw

    def _number(self, value: int | float) -> str:
        physical = value * self._scale + self._offset
        if self._is_float or not math.isfinite(physical):
            return f"{physical:.6g}"
        return f"{physical:.{self._decimals}f}"

    def _widest(self) -> int:
        if self._is_float:
            return MAX_VALUE_WIDTH
        top = 1 << self._length
        extremes = (-(top >> 1), (top >> 1) - 1) if self._is_signed else (0, top - 1)
        texts = [self._number(value) for value in extremes] + list(self._names.values())
        return min(MAX_VALUE_WIDTH, max(map(len, texts)))


def _decimals(number: float) -> int:
    """Digits after the point: 2 for 0.25."""
    return max(0, -Decimal(str(number)).normalize().as_tuple().exponent)
