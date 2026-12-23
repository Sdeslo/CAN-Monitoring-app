import random
from pathlib import Path

import cantools
import pytest
from cantools.database import Database
from cantools.database.can import Message, Signal
from cantools.database.conversion import LinearConversion

from can_monitor.core.frame import Frame
from can_monitor.database.document import Document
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
