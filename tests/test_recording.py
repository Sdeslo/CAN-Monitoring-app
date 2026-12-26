import csv
import time
from pathlib import Path

import can
import cantools
import numpy as np
import pytest

from can_monitor.core import recording as recording_module
from can_monitor.core.frame import Frame
from can_monitor.core.recording import Recording
from can_monitor.core.traffic import Traffic
from can_monitor.database.document import Document
from can_monitor.database.live import LiveDecoder
from can_monitor.logs import export as export_module
from can_monitor.logs.export import FORMATS, Export, ExportCancelled, ExportError, save
from can_monitor.logs.mdf_log import LogFile, decode

SAMPLE = Path(__file__).parent / "data" / "sample.dbc"
START_S = 1_790_000_000.25
KINDS = [
    Frame(START_S, 0x100, bytes(range(8)), 8),
    Frame(START_S + 0.001, 0x18FF50E5, b"\x01", 1, is_extended=True, is_sent=True),
    Frame(START_S + 0.002, 0x7DF, b"", 8, is_remote=True),
    Frame(START_S + 0.003, 0x200, bytes(range(12)), 12, is_fd=True),
    Frame(START_S + 0.004, 0x201, bytes(range(64)), 64, is_fd=True, has_bit_rate_switch=True),
    Frame(START_S + 0.005, 0x7AB, b"", 0),
]


@pytest.fixture(autouse=True)
def small_chunks(monkeypatch):
    """So that every format also goes through adding to a file already begun."""
    monkeypatch.setattr(export_module, "CHUNK_FRAMES", 40)


def record(frames: list[Frame]) -> Recording:
    recording = Recording()
    recording.add(frames)
    recording.stop()
    return recording


def export(label: str, frames: list[Frame], path: Path, **changes) -> Export:
    document = Document.open(SAMPLE)
    options = {"progress": lambda _: None, "is_cancelled": lambda: False} | changes
    job = Export(record(frames), path, document.database, LiveDecoder(document), **options)
    save(next(f for f in FORMATS if f.label == label), job)
    return job


def sample_frames(count: int) -> list[Frame]:
    generator = np.random.default_rng(3)
    messages = cantools.database.load_file(SAMPLE, strict=False).messages
    frames = []
    for i in range(count):
        message = messages[i % len(messages)]
        data = bytes(generator.integers(0, 256, message.length, dtype=np.uint8))
        frames.append(
            Frame(START_S + i / 1024, message.frame_id, data, len(data), message.is_extended_frame)
        )
    return frames


def test_every_kind_of_frame_comes_back_as_recorded(monkeypatch):
    monkeypatch.setattr(recording_module, "READ_BYTES", 100)
    frames = KINDS * 50
    chunks = list(record(frames).chunks(70))
    assert [len(chunk) for chunk in chunks] == [70, 70, 70, 70, 20]
    assert [frame for chunk in chunks for frame in chunk] == frames


def test_only_the_traffic_between_start_and_stop_is_recorded():
    traffic = Traffic()
    traffic.add(KINDS[:1])
    recording = traffic.recording = Recording()
    traffic.add(KINDS[1:3])
    recording.stop()
    traffic.add(KINDS[3:])
    assert list(recording.chunks(100)) == [KINDS[1:3]]


def test_a_full_disk_ends_the_recording_but_not_the_connection(monkeypatch):
    recording = Recording()
    recording.add(KINDS)
    monkeypatch.setattr(recording_module, "MIN_FREE_BYTES", 1 << 62)
    recording._next_space_check_s = time.monotonic()
    recording.add(KINDS)
    assert not recording.is_running
    assert "full" in recording.problem
    assert list(recording.chunks(100)) == [KINDS]


@pytest.mark.parametrize(
    "label", [f.label for f in FORMATS if f.suffix in (".mf4", ".asc", ".blf") and not f.is_decoded]
)
def test_other_tools_read_the_raw_frames_back(tmp_path, label):
    frames = KINDS * 20
    frames = [f._replace(time_s=START_S + i / 1000) for i, f in enumerate(frames)]
    suffix = next(f.suffix for f in FORMATS if f.label == label)
    path = tmp_path / f"log{suffix}"
    export(label, frames, path)
    with can.LogReader(path) as reader:
        messages = sorted(reader, key=lambda m: m.timestamp)
    assert len(messages) == len(frames)
    for message, frame in zip(messages, frames, strict=True):
        # Relative, because the ASC reader gives no other.
        elapsed_s = message.timestamp - messages[0].timestamp
        assert elapsed_s == pytest.approx(frame.time_s - START_S, abs=2e-6)
        assert (message.arbitration_id, message.is_extended_id) == (frame.can_id, frame.is_extended)
        assert (message.is_remote_frame, message.is_fd) == (frame.is_remote, frame.is_fd)
        assert message.bitrate_switch == frame.has_bit_rate_switch
        assert (bytes(message.data), message.is_rx) == (frame.data, not frame.is_sent)
        assert message.dlc == frame.length


def test_a_raw_mf4_decodes_in_the_log_viewer_like_a_decoded_one(tmp_path):
    frames = sample_frames(300)
    export("MF4, raw frames", frames, tmp_path / "raw.mf4")
    job = export("MF4, decoded signals", frames, tmp_path / "decoded.mf4")
    assert job.left_out_count == 0
    raw, done = LogFile(tmp_path / "raw.mf4"), LogFile(tmp_path / "decoded.mf4")
    decoded = decode(raw.frames(), cantools.database.load_file(SAMPLE, strict=False))
    expected = {(t.source, t.name): t for t in decoded.traces if len(t.values)}
    got = {(c.source, c.name): done.read(c) for c in done.channels()}
    assert got.keys() == expected.keys()
    for key, trace in expected.items():
        np.testing.assert_allclose(got[key].timestamps, trace.timestamps, atol=1e-9)
        np.testing.assert_allclose(got[key].values, trace.values, err_msg=str(key))
        assert got[key].unit == trace.unit
    assert got["EngineData", "Gear"].value_names.items() <= (
        expected["EngineData", "Gear"].value_names.items()
    )
    assert got["EngineData", "Gear"].value_names
    raw.close()
    done.close()


def test_a_csv_has_one_row_per_raw_frame(tmp_path):
    export("CSV, raw frames", KINDS, tmp_path / "log.csv")
    rows = list(csv.reader((tmp_path / "log.csv").open(encoding="utf-8-sig")))
    assert rows[1] == ["0.000000", "100", "11", "CAN", "Rx", "8", "00 01 02 03 04 05 06 07"]
    assert rows[2] == ["0.001000", "18FF50E5", "29", "CAN", "Tx", "1", "01"]
    assert [row[3] for row in rows[3:]] == ["Remote", "FD", "FD BRS", "CAN"]


def test_a_decoded_csv_gives_each_signal_a_column_and_counts_unknown_frames(tmp_path):
    frames = sample_frames(100)
    job = export("CSV, decoded signals", [*frames, KINDS[-1]], tmp_path / "log.csv")
    assert job.left_out_count == 1
    with (tmp_path / "log.csv").open(encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))
    assert len(rows) == 100
    database = cantools.database.load_file(SAMPLE, strict=False)
    for frame, row in zip(frames, rows, strict=True):
        message = database.get_message_by_frame_id(frame.can_id)
        assert row["Message"] == message.name
        expected = message.decode(frame.data, decode_choices=False, allow_unknown_mux=True)
        got = {
            title.split(".", 1)[1].split(" (")[0]: float(value)
            for title, value in list(row.items())[3:]
            if value
        }
        assert got == pytest.approx(expected, rel=1e-9)


@pytest.mark.parametrize("log_format", FORMATS, ids=lambda f: f.label)
def test_a_cancelled_or_failed_save_leaves_the_existing_file_alone(tmp_path, log_format):
    path = tmp_path / f"log{log_format.suffix}"
    path.write_bytes(b"precious")
    with pytest.raises(ExportCancelled):
        export(log_format.label, KINDS, path, is_cancelled=lambda: True)
    if log_format.is_decoded:
        with pytest.raises(ExportError, match="no message"):
            export(log_format.label, KINDS[-1:], path)
    assert path.read_bytes() == b"precious"
    assert list(tmp_path.iterdir()) == [path]
