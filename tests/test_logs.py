from pathlib import Path

import cantools
import numpy as np
import pytest
from conftest import write_can_log

from can_monitor.logs.mdf_log import LogFile, decode

SAMPLE = Path(__file__).parent / "data" / "sample.dbc"

# Bit layouts the sample doesn't have: Motorola across bytes, signed, 64-bit float.
LAYOUTS_DBC = """VERSION ""
BS_:
BU_: ECU
BO_ 768 Layouts: 8 ECU
 SG_ MotorolaWide : 7|12@0+ (0.5,10) [0|0] "" ECU
 SG_ MotorolaSigned : 11|10@0- (1,0) [0|0] "" ECU
 SG_ IntelSigned : 32|13@1- (0.1,-3) [0|0] "" ECU
 SG_ Small : 45|3@1+ (1,0) [0|0] "" ECU
BO_ 769 Doubles: 8 ECU
 SG_ Double : 0|64@1- (2,1) [0|0] "" ECU
BO_ 770 MotorolaFull: 8 ECU
 SG_ Big : 7|64@0+ (1,0) [0|0] "" ECU
SIG_VALTYPE_ 769 Double : 2;
"""


def random_frames(database, count: int, seed: int = 1):
    generator = np.random.default_rng(seed)
    frames = []
    for i in range(count):
        message = database.messages[i % len(database.messages)]
        data = bytes(generator.integers(0, 256, message.length, dtype=np.uint8))
        frames.append((i * 0.001, message.frame_id, message.is_extended_frame, data))
    return frames


@pytest.mark.parametrize(
    "database",
    [
        cantools.database.load_file(SAMPLE, strict=False),
        cantools.database.load_string(LAYOUTS_DBC, strict=False),
    ],
    ids=["sample", "layouts"],
)
def test_decoding_a_log_gives_what_cantools_gives_frame_by_frame(tmp_path, database):
    frames = random_frames(database, 600)
    log = LogFile(write_can_log(tmp_path / "log.mf4", frames))
    decoded = decode(log.frames(), database)

    expected: dict[tuple[str, str], list[tuple[float, float]]] = {}
    for time, frame_id, _, data in frames:
        message = database.get_message_by_frame_id(frame_id)
        values = message.decode(data, decode_choices=False, allow_unknown_mux=True)
        for name, value in values.items():
            expected.setdefault((message.name, name), []).append((time, float(value)))
    got = {(t.source, t.name): t for t in decoded.traces if len(t.timestamps)}
    assert got.keys() == expected.keys()
    for key, points in expected.items():
        times, values = zip(*points, strict=True)
        np.testing.assert_allclose(got[key].timestamps, times)
        np.testing.assert_allclose(got[key].values, values, rtol=1e-12, err_msg=str(key))
    assert (decoded.frame_count, decoded.decoded_count) == (600, 600)


def test_frames_the_database_does_not_know_are_counted_by_id(tmp_path):
    database = cantools.database.load_file(SAMPLE, strict=False)
    frames = [
        (0.0, 0x100, False, bytes(8)),
        (0.1, 0x7AB, False, bytes(2)),
        (0.2, 0x100, True, bytes(8)),  # Same number as EngineData, but a 29-bit ID.
        (0.3, 0x100, False, bytes(3)),  # EngineData has 8 bytes.
    ]
    decoded = decode(LogFile(write_can_log(tmp_path / "log.mf4", frames)).frames(), database)
    assert decoded.decoded_count == 2
    assert decoded.unknown_ids == [(0x7AB, False), (0x100, True)]
    assert decoded.short_count == 1
    engine = {t.name: t.timestamps.tolist() for t in decoded.traces if t.source == "EngineData"}
    assert engine["CoolantTemp"] == [0.0, 0.3]  # Its bits 16-23 arrived.
    assert engine["Gear"] == [0.0]  # Bits 24-26 didn't.


def test_value_tables_come_with_the_decoded_signal(tmp_path):
    database = cantools.database.load_file(SAMPLE, strict=False)
    data = bytes([0, 0, 0, 3, 0, 0, 0, 0])
    log = LogFile(write_can_log(tmp_path / "log.mf4", [(0.0, 0x100, False, data)]))
    gear = next(t for t in decode(log.frames(), database).traces if t.name == "Gear")
    assert gear.values.tolist() == [3]
    assert gear.value_names[3] == "Drive"


def test_a_log_already_decoded_lists_its_signals_and_reads_them(tmp_path):
    times = np.array([0.0, 0.5, 1.0])
    path = write_can_log(
        tmp_path / "decoded.mf4", [], {"BatteryVoltage": (times, np.array([12.1, 12.4, 12.3]), "V")}
    )
    log = LogFile(path)
    assert log.frames() is None
    (channel,) = log.channels()
    trace = log.read(channel)
    assert (trace.name, trace.unit) == ("BatteryVoltage", "V")
    assert trace.values.tolist() == [12.1, 12.4, 12.3]


def test_a_value_table_stored_in_the_log_names_the_values(tmp_path):
    times = np.array([0.0, 1.0, 2.0])
    table = {0: "Pedal_OK", 1: "Pedal_Fault", 2: "Unused"}
    path = write_can_log(
        tmp_path / "decoded.mf4", [], {"PedalState": (times, np.array([0, 1, 0], "u1"), "", table)}
    )
    log = LogFile(path)
    trace = log.read(log.channels()[0])
    assert trace.values.tolist() == [0, 1, 0]
    assert trace.value_names == {0: "Pedal_OK", 1: "Pedal_Fault"}


def test_a_file_that_is_not_a_log_is_refused_with_a_reason(tmp_path):
    path = tmp_path / "notes.mf4"
    path.write_text("not a log")
    with pytest.raises(ValueError, match="notes.mf4"):
        LogFile(path)
