from pathlib import Path

import cantools
import pytest
from cantools.database.can import Message, Signal

from can_monitor.database import fields
from can_monitor.database.checks import find_problems
from can_monitor.database.document import BACKUP_SUFFIX, Document
from can_monitor.database.layout import signal_bits

SAMPLE = Path(__file__).parent / "data" / "sample.dbc"
MESSAGE = {f.key: f for f in fields.MESSAGE_FIELDS}
SIGNAL = {f.key: f for f in fields.SIGNAL_FIELDS}


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    path = tmp_path / "sample.dbc"
    path.write_bytes(SAMPLE.read_bytes())
    return path


def dbc_text(document: Document) -> str:
    return document.database.as_dbc_string(sort_signals=None, sort_attribute_signals=None)


def test_saving_an_unchanged_file_keeps_everything_it_held(copy):
    Document.open(copy).save()
    saved = copy.read_text("cp1252")
    for expected in [
        'VERSION "1.2"',
        "BU_: ECU Display Logger",
        "VAL_TABLE_ GearTable",
        'CM_ "Database for tests, made up.";',
        'CM_ SG_ 256 EngineSpeed "Crankshaft speed.\nSecond line.";',
        'BA_ "NodeLayerModules" BU_ ECU "CANoeILNVector.dll";',
        'BA_ "CustomOwnerAttr" BO_ 512 171;',
        'BA_ "GenSigStartValue" SG_ 256 CoolantTemp 40',
        "SIG_GROUP_ 256 Drive 1 : EngineSpeed Gear;",
        "SIG_VALTYPE_ 256 Power : 1;",
        "EV_ TestEnv: 0 [0|100]",
        "SG_ ValueB m1 : 8|16@1+",
        "BO_ 1024 FdBig: 64 ECU",
    ]:
        assert expected in saved
    # Signals stay in the file's order, not sorted by start bit.
    assert saved.index("SG_ BrakeLight") < saved.index("SG_ Counter")


def test_the_first_save_keeps_the_original_beside_it_and_later_saves_do_not_replace_it(copy):
    document = Document.open(copy)
    message = document.database.messages[0]
    document.set_field(message, MESSAGE["name"], "Renamed")
    document.save()
    document.set_field(message, MESSAGE["name"], "RenamedAgain")
    document.save()
    assert copy.with_name(copy.name + BACKUP_SUFFIX).read_bytes() == SAMPLE.read_bytes()
    assert "BO_ 256 RenamedAgain" in copy.read_text("cp1252")


def test_edits_are_stored_in_the_saved_file(copy):
    document = Document.open(copy)
    message = document.database.get_message_by_name("EngineData")
    signal = message.get_signal_by_name("CoolantTemp")
    document.set_field(message, MESSAGE["cycle_time"], "20")
    document.set_value(message, MESSAGE["is_fd"], True)
    document.set_field(message, MESSAGE["senders"], "ECU, Gateway")
    document.set_field(signal, SIGNAL["scale"], "0.5")
    document.set_field(signal, SIGNAL["byte_order"], "Motorola")
    document.set_value(signal, fields.VALUE_NAMES, {0: "Off", 1: "On"})
    document.set_field(signal, fields.COMMENT, 'Says "hot"')
    document.save()

    reloaded = cantools.database.load_file(copy, strict=False)
    message = reloaded.get_message_by_name("EngineData")
    signal = message.get_signal_by_name("CoolantTemp")
    assert (message.cycle_time, message.is_fd, message.senders) == (20, True, ["ECU", "Gateway"])
    assert "Gateway" in [node.name for node in reloaded.nodes]
    assert (signal.scale, signal.byte_order, signal.comment) == (0.5, "big_endian", 'Says "hot"')
    assert {value: str(name) for value, name in signal.choices.items()} == {0: "Off", 1: "On"}


def test_undoing_every_edit_gives_back_the_original_and_redo_repeats_them(copy):
    document = Document.open(copy)
    original = dbc_text(document)
    message = document.database.messages[0]
    document.set_field(message, MESSAGE["name"], "Renamed")
    document.set_field(message, MESSAGE["senders"], "NewNode")
    signal = document.add_signal(message)
    document.delete_signal(message, message.signals[0])
    document.delete_message(document.database.messages[1])
    edited = dbc_text(document)
    for _ in range(5):
        document.undo()
    assert dbc_text(document) == original
    assert not document.is_modified
    for _ in range(5):
        document.redo()
    assert dbc_text(document) == edited
    assert signal in message.signals


def test_renaming_or_deleting_a_signal_updates_its_group_and_multiplexed_signals(copy):
    document = Document.open(copy)
    engine = document.database.get_message_by_name("EngineData")
    document.set_field(engine.signals[0], SIGNAL["name"], "Rpm")
    document.delete_signal(engine, engine.get_signal_by_name("Gear"))
    mux = document.database.get_message_by_name("J1939Like")
    document.set_field(mux.signals[0], SIGNAL["name"], "Selector")
    document.save()
    saved = copy.read_text("cp1252")
    assert "SIG_GROUP_ 256 Drive 1 : Rpm;" in saved
    reloaded = cantools.database.load_file(copy, strict=False).get_message_by_name("J1939Like")
    assert {s.multiplexer_signal for s in reloaded.signals[1:]} == {"Selector"}


def test_a_multiplexer_that_still_selects_signals_cannot_be_deleted(copy):
    document = Document.open(copy)
    message = document.database.get_message_by_name("J1939Like")
    with pytest.raises(ValueError, match="delete those first"):
        document.delete_signal(message, message.signals[0])


def test_a_new_database_with_one_message_can_be_saved_and_read_back(tmp_path):
    document = Document()
    message = document.add_message()
    document.add_signal(message)
    document.add_signal(message)
    path = tmp_path / "new.dbc"
    document.save(path)
    reloaded = cantools.database.load_file(path)
    assert [s.start for s in reloaded.get_message_by_name(message.name).signals] == [0, 8]


@pytest.mark.parametrize(
    ("field", "text"),
    [
        ("name", "2fast"),
        ("name", "with space"),
        ("frame_id", "20000000"),
        ("frame_id", "xyz"),
        ("length", "9"),
        ("cycle_time", "-1"),
        ("scale", "0"),
    ],
)
def test_values_a_dbc_file_cannot_hold_are_refused(copy, field, text):
    document = Document.open(copy)
    item = document.database.messages[0]
    if field in SIGNAL and field not in MESSAGE:
        item = item.signals[0]
    with pytest.raises(ValueError):
        document.set_field(item, MESSAGE.get(field) or SIGNAL[field], text)
    assert not document.is_modified


def test_a_float_signal_must_have_32_or_64_bits(copy):
    document = Document.open(copy)
    signal = document.database.messages[0].signals[0]
    with pytest.raises(ValueError, match="32 or 64"):
        document.set_value(signal, SIGNAL["value_type"], fields.FLOAT)


def test_a_character_outside_the_dbc_encoding_is_refused_on_save_without_touching_the_file(copy):
    document = Document.open(copy)
    document.set_field(document.database.messages[0], fields.COMMENT, "→")
    with pytest.raises(ValueError, match="→"):
        document.save()
    assert copy.read_bytes() == SAMPLE.read_bytes()


@pytest.mark.parametrize(
    ("byte_order", "start", "length", "bits"),
    [
        ("little_endian", 4, 6, [4, 5, 6, 7, 8, 9]),
        ("big_endian", 7, 8, [7, 6, 5, 4, 3, 2, 1, 0]),
        ("big_endian", 3, 8, [3, 2, 1, 0, 15, 14, 13, 12]),
    ],
)
def test_signal_bits_follow_the_dbc_numbering(byte_order, start, length, bits):
    assert signal_bits(Signal("S", start, length, byte_order)) == bits


def problems_of(*signals: Signal, length: int = 8) -> list[str]:
    database = cantools.database.Database(strict=False)
    database.messages.append(Message(0x100, "M", length, list(signals), strict=False))
    database.refresh()
    return [p.text for p in find_problems(database)]


def test_overlapping_signals_and_signals_past_the_end_are_reported():
    assert problems_of(Signal("A", 0, 8), Signal("B", 4, 8)) == ["Uses the same bits as B."]
    assert problems_of(Signal("A", 60, 8)) == ["Goes past the end of the 8-byte message."]


def test_multiplexed_signals_may_share_bits_when_never_present_together():
    mux = Signal("Mux", 0, 8, is_multiplexer=True)
    a = Signal("A", 8, 8, multiplexer_ids=[0], multiplexer_signal="Mux")
    b = Signal("B", 8, 8, multiplexer_ids=[1], multiplexer_signal="Mux")
    assert problems_of(mux, a, b) == []


def test_a_range_the_signal_cannot_reach_is_reported():
    assert problems_of(Signal("A", 0, 8, minimum=0, maximum=300)) != []
    assert problems_of(Signal("A", 0, 8, minimum=0, maximum=255)) == []


def test_the_sample_file_has_no_warnings():
    assert [p.text for p in find_problems(Document.open(SAMPLE).database)] == []


def test_renaming_a_node_renames_it_everywhere_and_deleting_it_removes_it_everywhere(copy):
    document = Document.open(copy)
    ecu, display, logger = document.database.nodes
    original = dbc_text(document)
    document.edit_nodes([(ecu, "Engine"), (display, "Display"), (None, "Gateway")])
    document.save()
    reloaded = cantools.database.load_file(copy, strict=False)
    assert [node.name for node in reloaded.nodes] == ["Engine", "Display", "Gateway"]
    engine = reloaded.get_message_by_name("EngineData")
    assert engine.senders == ["Engine"]
    assert engine.get_signal_by_name("EngineSpeed").receivers == ["Display"]
    assert reloaded.get_message_by_name("Status").get_signal_by_name("Counter").receivers == [
        "Engine"
    ]
    assert 'BA_ "NodeLayerModules" BU_ Engine "CANoeILNVector.dll";' in copy.read_text("cp1252")
    document.undo()
    assert dbc_text(document) == original


@pytest.mark.parametrize("names", [["ECU", "ECU"], ["ECU", "2bad"]])
def test_repeated_or_invalid_node_names_are_refused(copy, names):
    document = Document.open(copy)
    with pytest.raises(ValueError):
        document.edit_nodes([(None, name) for name in names])
    assert not document.is_modified


@pytest.mark.parametrize(
    ("rows", "names"),
    [
        ([("Park", "0"), ("Drive", "0x3"), ("", "")], {0: "Park", 3: "Drive"}),
        ([("Reverse", "-1")], {-1: "Reverse"}),
    ],
)
def test_value_table_rows_become_value_names(rows, names):
    assert fields.value_names_from_rows(rows) == names


@pytest.mark.parametrize("rows", [[("", "1")], [("A", "x")], [("A", "1"), ("B", "1")]])
def test_invalid_value_table_rows_are_refused(rows):
    with pytest.raises(ValueError, match="Row"):
        fields.value_names_from_rows(rows)


def test_a_signal_can_become_the_multiplexer_and_others_present_for_its_values(copy):
    document = Document.open(copy)
    status = document.database.get_message_by_name("Status")
    counter, brake = status.get_signal_by_name("Counter"), status.get_signal_by_name("BrakeLight")
    original = dbc_text(document)
    document.set_field(counter, fields.MODE, "Multiplexer")
    document.set_field(brake, fields.MODE, "m=3")
    document.save()
    reloaded = cantools.database.load_file(copy, strict=False).get_message_by_name("Status")
    assert reloaded.get_signal_by_name("Counter").is_multiplexer
    brake_light = reloaded.get_signal_by_name("BrakeLight")
    assert (brake_light.multiplexer_ids, brake_light.multiplexer_signal) == ([3], "Counter")
    assert fields.MODE.format(fields.MODE.get(brake)) == "m=3"
    document.undo()
    document.undo()
    assert dbc_text(document) == original


def test_a_signal_present_for_several_values_is_saved_and_read_back(copy):
    document = Document.open(copy)
    message = document.database.get_message_by_name("J1939Like")
    document.set_field(message.get_signal_by_name("ValueB"), fields.MODE, "m=1, 4")
    document.save()
    reloaded = cantools.database.load_file(copy, strict=False).get_message_by_name("J1939Like")
    assert reloaded.get_signal_by_name("ValueB").multiplexer_ids == [1, 4]


@pytest.mark.parametrize(
    ("message", "signal", "mode", "reason"),
    [
        ("Status", "BrakeLight", "m=1", "Multiplexer first"),
        ("J1939Like", "ValueA", "Multiplexer", "already the multiplexer"),
        ("J1939Like", "Mux", "Signal", "another mode first"),
        ("J1939Like", "ValueA", "m=x", "for example"),
        ("EngineData", "Power", "Multiplexer", "float"),
    ],
)
def test_modes_that_simple_multiplexing_cannot_hold_are_refused(
    copy, message, signal, mode, reason
):
    document = Document.open(copy)
    item = document.database.get_message_by_name(message).get_signal_by_name(signal)
    with pytest.raises(ValueError, match=reason):
        document.set_field(item, fields.MODE, mode)
    assert not document.is_modified


def test_a_multiplexer_value_too_large_for_the_multiplexer_is_reported():
    mux = Signal("Mux", 0, 2, is_multiplexer=True)
    value = Signal("A", 8, 8, multiplexer_ids=[4], multiplexer_signal="Mux")
    assert problems_of(mux, value) == ["Mux has 2 bits: it can't hold 4."]
