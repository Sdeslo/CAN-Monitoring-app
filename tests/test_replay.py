import threading
import time
from pathlib import Path

import can
import numpy as np
import pytest
from conftest import write_can_log

from can_monitor.core.frame import Frame
from can_monitor.core.recording import EXTENDED, Recording
from can_monitor.core.replay import LoggedFrames, Replay
from can_monitor.core.sender import REPLAY_KEY, Sender
from can_monitor.database.document import Document
from can_monitor.database.live import LiveDecoder
from can_monitor.logs.can_log import ReadCancelled, read_can_log
from can_monitor.logs.export import FORMATS, Export, save

FRAMES = [
    Frame(1000.0, 0x100, b"\1\2\3", 3),
    Frame(1000.01, 0x18FF50E5, bytes(range(8)), 8, is_extended=True, is_sent=True),
    Frame(1000.02, 0x7DF, b"", 8, is_remote=True),
    Frame(1000.03, 0x400, bytes(range(12)), 12, is_fd=True, has_bit_rate_switch=True),
    Frame(1000.05, 0x100, b"", 0),
]


def make_log(times: list[float]) -> LoggedFrames:
    """One byte each, which counts from 0."""
    count = len(times)
    return LoggedFrames(
        np.array(times),
        np.full(count, 0x100, dtype=np.uint32),
        np.ones(count, dtype=np.uint8),
        np.zeros(count, dtype=np.uint8),
        np.zeros(count, dtype=np.uint8),
        ["Channel 1"],
        np.arange(count),
        bytes(range(count)),
    )


def wait_until(condition) -> None:
    deadline_s = time.monotonic() + 3
    while not condition():
        assert time.monotonic() < deadline_s
        time.sleep(0.001)


@pytest.mark.parametrize("suffix", [".mf4", ".asc", ".blf"])
def test_a_saved_recording_reads_back_as_the_same_frames(tmp_path, suffix):
    recording = Recording()
    recording.add(FRAMES)
    recording.stop()
    document = Document()
    log_format = next(f for f in FORMATS if f.suffix == suffix and not f.is_decoded)
    path = tmp_path / f"log{suffix}"
    save(
        log_format,
        Export(
            recording,
            path,
            document.database,
            LiveDecoder(document),
            lambda share: None,
            lambda: False,
        ),
    )
    recording.close()
    log = read_can_log(path)
    assert log.channel_names == ["Channel 1"]
    for row, frame in enumerate(FRAMES):
        read = log.frame(row)
        assert read[1:] == frame[1:]
        assert read.time_s == pytest.approx(frame.time_s - 1000, abs=1e-4)


def test_a_logger_file_without_direction_or_fd_flags_is_read(tmp_path):
    path = write_can_log(
        tmp_path / "log.mf4",
        [(5.0, 0x100, False, b"\1\2"), (5.5, 0x18FF0001, True, bytes(range(64)))],
    )
    log = read_can_log(path)
    first, second = log.frame(0), log.frame(1)
    assert (first.time_s, first.data, first.is_fd) == (0.0, b"\1\2", False)
    assert (second.time_s, second.can_id, second.is_extended) == (0.5, 0x18FF0001, True)
    assert second.data == bytes(range(64)) and second.is_fd


def test_channels_and_error_frames_of_a_log(tmp_path):
    path = tmp_path / "log.blf"
    with can.BLFWriter(path) as writer:
        for i, channel in enumerate((1, 0, 1)):
            writer.on_message_received(
                can.Message(1000 + i, 0x100 + i, is_extended_id=False, channel=channel, data=[i])
            )
        writer.on_message_received(can.Message(1003, is_error_frame=True, channel=0))
    log = read_can_log(path)
    assert log.channel_names == ["Channel 1", "Channel 2"]
    assert log.channels.tolist() == [1, 0, 1]


def test_files_that_cannot_be_replayed_say_why(tmp_path):
    decoded = write_can_log(tmp_path / "decoded.mf4", [], {"Speed": ([0.0, 1.0], [1.0, 2.0], "")})
    broken = tmp_path / "broken.blf"
    broken.write_bytes(b"nothing like a log")
    for path, reason in (
        (decoded, "no raw CAN frames"),
        (broken, "isn't a readable log"),
        (Path("log.txt"), "isn't an MF4"),
    ):
        with pytest.raises(ValueError, match=reason):
            read_can_log(path)
    raw = write_can_log(tmp_path / "raw.mf4", [(0.0, 1, False, b"")])
    with pytest.raises(ReadCancelled):
        read_can_log(raw, is_cancelled=lambda: True)


def play(replay: Replay, end_s: float) -> list[tuple[float, int]]:
    """When each frame leaves, on a perfect bus: (time, its byte)."""
    replay.start(0.0)
    played = []
    while (next_s := replay.next_s) is not None and next_s <= end_s:
        played.append((round(next_s, 6), replay.take(next_s).data[0]))
    return played


def test_the_timing_follows_the_start_time_the_speed_and_the_loop():
    log = make_log([0.0, 1.0, 1.5, 3.0])
    assert play(Replay(log, [1, 2, 3], 0.5, 3.0), 99) == [(0.5, 1), (1.0, 2), (2.5, 3)]
    assert play(Replay(log, [0, 2], 0.0, 3.0, speed=2.0), 99) == [(0.0, 0), (0.75, 2)]
    looping = Replay(log, [0, 2], 0.0, 2.0, is_looping=True)
    assert play(looping, 4.0) == [(0.0, 0), (1.5, 2), (2.0, 0), (3.5, 2), (4.0, 0)]


def test_a_late_replay_moves_back_and_a_pause_does_not_count_as_late():
    replay = Replay(make_log([0.0, 1.0, 1.5]), [0, 1, 2], 0.0, 1.5)
    replay.start(10.0)
    replay.take(10.0)
    replay.pause(10.5)
    assert replay.next_s is None and replay.position_s(99) == 0.5
    replay.resume(20.5)
    assert replay.next_s == 21.0
    replay.take(21.03)
    assert replay.behind_s == 0 and replay.next_s == 21.5
    replay.take(22.5)
    assert replay.behind_s == 1.0 and replay.next_s is None


def test_the_sender_plays_every_frame_in_order_beside_a_repeat():
    sent = []
    sender = Sender(lambda frame: sent.append((time.perf_counter(), frame)))
    repeated = Frame(0, 1, b"\xff", 1)
    sender.repeat("a", repeated, 0.01)
    replay = Replay(make_log([i * 0.004 for i in range(100)]), range(100), 0.0, 0.396)
    sender.start_replay(replay)
    wait_until(lambda: replay.is_finished)
    played = [(when, frame) for when, frame in sent if frame.can_id == 0x100]
    assert [frame.data[0] for _, frame in played] == list(range(100))
    assert sender.counts[REPLAY_KEY] == 100 and sender.replay is None
    # Loose: a busy test machine is late now and then.
    assert 0.38 < played[-1][0] - played[0][0] < 0.6
    assert sender.counts["a"] > 20
    sender.close()


def test_a_replay_waits_while_the_bus_is_behind_and_loses_nothing():
    sent, is_blocked = [], threading.Event()
    is_blocked.set()
    sender = Sender(sent.append, waiting_count=lambda: 1000 if is_blocked.is_set() else 0)
    replay = Replay(make_log([i * 0.001 for i in range(50)]), range(50), 0.0, 0.049)
    sender.start_replay(replay)
    time.sleep(0.2)
    assert sent == []
    is_blocked.clear()
    wait_until(lambda: replay.is_finished)
    assert [frame.data[0] for frame in sent] == list(range(50))
    assert replay.behind_s > 0.15
    sender.close()


@pytest.mark.parametrize("stop", [Sender.stop_replay, Sender.stop_all, Sender.close])
def test_nothing_of_a_replay_is_sent_after_a_stop(stop):
    sent = []
    sender = Sender(sent.append)
    log = make_log([i * 0.001 for i in range(200)])
    sender.start_replay(Replay(log, range(200), 0.0, 0.199, is_looping=True))
    wait_until(lambda: len(sent) > 5)
    stop(sender)
    time.sleep(0.02)
    count = len(sent)
    time.sleep(0.05)
    assert len(sent) == count
    sender.close()


def test_flags_match_the_ids():
    log = make_log([0.0, 1.0])
    log.flags[1] = EXTENDED
    assert log.is_extended.tolist() == [False, True] and log.frame(1).is_extended
