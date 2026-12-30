import random
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import cantools
import pytest
from cantools.database import Database
from cantools.database.can import Message, Signal
from cantools.database.conversion import LinearConversion

from can_monitor.core.frame import Frame
from can_monitor.database.document import Document
from can_monitor.database.layout import signal_bits
from can_monitor.database.live import LiveDecoder

SAMPLE = Path(__file__).parent / "data" / "sample.dbc"


def decode(document: Document, can_id: int, data: bytes, **options) -> list[str]:
    frame = Frame(0.0, can_id, data, len(data), **options)
    return [" ".join(text.split()) for text in LiveDecoder(document).signal_texts(frame)]


def test_values_have_their_factor_unit_and_name():
    document = Document.open(SAMPLE)
    data = bytes([0x10, 0x27, 130, 3]) + bytes(4)
    assert decode(document, 0x100, data) == [
        "EngineSpeed 2500.00 rpm",
        "CoolantTemp 90 degC",
        "Gear Drive",
        "Power 0 W",
    ]


def test_only_the_selected_multiplexed_signal_shows_and_the_others_survive_a_surprise():
    document = Document.open(SAMPLE)
    j1939 = {"can_id": 0x18FE_F0E5, "is_extended": True}
    assert decode(document, data=bytes([1, 100, 0, 0]), **j1939) == ["Mux 1", "ValueB 1.00 A"]
    assert decode(document, data=bytes([9, 100, 0, 0]), **j1939) == ["Mux 9"]


def test_short_remote_and_unknown_frames_show_what_they_have():
    document = Document.open(SAMPLE)
    assert decode(document, 0x100, bytes([0, 0, 40])) == [
        "EngineSpeed 0.00 rpm",
        "CoolantTemp 0 degC",
    ]
    assert decode(document, 0x100, b"", is_remote=True) == []
    assert decode(document, 0x100, bytes(8), is_extended=True) == []
    assert decode(document, 0x7FF, bytes(8)) == []


def test_an_edit_makes_the_decoder_outdated():
    document = Document.open(SAMPLE)
    decoder = LiveDecoder(document)
    assert decoder.is_current(document)
    document.add_message()
    assert not decoder.is_current(document)


@pytest.mark.parametrize("byte_order", ["little_endian", "big_endian"])
def test_values_match_cantools(byte_order):
    rng = random.Random(1)
    for _ in range(300):
        is_float = rng.random() < 0.2
        length = rng.choice([32, 64]) if is_float else rng.randint(1, 64)
        start = rng.randrange(64)
        is_signed = rng.random() < 0.5
        conversion = LinearConversion(rng.choice([1, 0.25, 2]), rng.choice([0, -40]), is_float)
        signal = Signal("S", start, length, byte_order, is_signed, conversion=conversion)
        try:
            message = Message(0x100, "M", 8, [signal], strict=True)
        except cantools.database.Error:
            continue  # The signal doesn't fit in the message.
        data = rng.randbytes(8)
        expected = message.decode(data)["S"]
        text = decode(Document(Database([message])), 0x100, data)[0].removeprefix("S ")
        assert float(text) == pytest.approx(expected, rel=1e-5, nan_ok=True)


@pytest.mark.parametrize("byte_order", ["little_endian", "big_endian"])
def test_a_written_value_is_what_cantools_reads_and_other_bits_stay(byte_order):
    rng = random.Random(2)
    written = 0
    while written < 200:
        length, start = rng.randint(1, 64), rng.randrange(64)
        is_signed, scale = rng.random() < 0.5, rng.choice([1, 0.25, -2])
        conversion = LinearConversion(scale, rng.choice([0, -40]), False)
        signal = Signal("S", start, length, byte_order, is_signed, conversion=conversion)
        try:
            message = Message(0x100, "M", 8, [signal], strict=True)
        except cantools.database.Error:
            continue
        database = Database([message])
        document = Document()
        document.database = database
        decoder = LiveDecoder(document)
        low = -(1 << length - 1) if is_signed else 0
        raw = rng.randint(low, low + (1 << length) - 1)
        value = Fraction(raw) * Fraction(str(scale)) + Fraction(conversion.offset)
        before = Frame(0, 0x100, rng.randbytes(8), 8)
        after = decoder.with_value(before, "S", f"{Decimal(value.numerator) / value.denominator:f}")
        assert message.decode(after.data, scaling=False)["S"] == raw
        mask = sum(1 << bit for bit in signal_bits(signal))
        old, new = (int.from_bytes(frame.data, "little") for frame in (before, after))
        assert old & ~mask == new & ~mask
        written += 1


def test_a_value_is_written_by_name_or_number_and_refused_when_it_cannot_fit():
    decoder = LiveDecoder(Document.open(SAMPLE))
    frame = Frame(0, 0x100, bytes(8), 8)
    frame = decoder.with_value(frame, "Gear", "drive")
    frame = decoder.with_value(frame, "EngineSpeed", "2500,25")
    frame = decoder.with_value(frame, "Power", "-1.5")
    values = {signal.name: signal.text for signal in decoder.inputs(frame)}
    assert values == {
        "EngineSpeed": "2500.25",
        "CoolantTemp": "-40",
        "Gear": "Drive",
        "Power": "-1.5",
    }
    for name, text in (
        ("EngineSpeed", "20000"),
        ("EngineSpeed", "-1"),
        ("Gear", "Fifth"),
        ("Gear", "nan"),
        ("Power", "1e39"),
        ("Power", "1e999999999"),
    ):
        with pytest.raises(ValueError):
            decoder.with_value(frame, name, text)


def test_a_template_has_the_database_start_values_and_cycle_time():
    decoder = LiveDecoder(Document.open(SAMPLE))
    engine = next(t for t in decoder.templates() if t.name == "EngineData")
    assert engine.cycle_ms == 10
    # GenSigStartValue is before the factor and the offset.
    assert engine.frame.data == bytes([0, 0, 40, 0, 0, 0, 0, 0])
    fd = next(t for t in decoder.templates() if t.name == "FdBig")
    assert fd.frame.is_fd and fd.frame.length == 64


def test_random_frames_keep_to_the_ranges_names_and_multiplexer_values():
    document = Document.open(SAMPLE)
    decoder = LiveDecoder(document)
    database = cantools.database.load_file(SAMPLE)
    gears, multiplexers, speeds = set(), set(), []
    for template in decoder.templates():
        message = database.get_message_by_name(template.name)
        for _ in range(300):
            frame = decoder.random_frame(template.frame)
            assert frame._replace(data=b"") == template.frame._replace(data=b"")
            values = message.decode(frame.data, decode_choices=False)
            for signal in message.signals:
                if signal.name in values and signal.minimum != signal.maximum:
                    assert signal.minimum <= values[signal.name] <= signal.maximum
            gears.add(values.get("Gear"))
            multiplexers.add(values.get("Mux"))
            speeds.append(values.get("EngineSpeed", 0))
    assert gears == {None, 0, 1, 2, 3}
    assert multiplexers == {None, 0, 1}
    assert max(speeds) > 14000


@pytest.mark.parametrize("scale", [-0.5, 0.1, 3])
def test_random_values_stay_in_odd_ranges(scale):
    for is_signed, low, high in ((True, -7, 7), (False, 0, 10), (False, 1000, 5000)):
        signal = Signal(
            "S",
            0,
            6,
            is_signed=is_signed,
            conversion=LinearConversion(scale, 0, is_float=False),
            minimum=low,
            maximum=high,
        )
        document = Document(Database(messages=[Message(1, "M", 1, [signal])]))
        decoder = LiveDecoder(document)
        frame = decoder.templates()[0].frame
        ends = [scale * raw for raw in ((-32, 31) if is_signed else (0, 63))]
        is_reachable = low <= max(ends) and high >= min(ends)
        for _ in range(200):
            value = decoder.physical_value(decoder.random_frame(frame), "S")
            assert not is_reachable or low - 1e-9 <= value <= high + 1e-9


def test_messages_are_listed_by_the_node_that_sends_them():
    document = Document.open(SAMPLE)
    document.database.messages[1].senders.clear()
    nodes = LiveDecoder(document).templates_by_node()
    assert {name: [t.name for t in templates] for name, templates in nodes.items()} == {
        "ECU": ["EngineData", "J1939Like", "FdBig"],
        "Display": [],
        "Logger": [],
        "": ["Status"],
    }
