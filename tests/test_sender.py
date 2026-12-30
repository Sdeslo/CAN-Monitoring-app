import threading
import time

from can_monitor.buses.bus import SendError
from can_monitor.core.frame import Frame
from can_monitor.core.sender import MAX_WAITING, Sender

A, B = Frame(0, 1, b"\1", 1), Frame(0, 1, b"\2", 1)


def wait_until(condition) -> None:
    deadline_s = time.monotonic() + 3
    while not condition():
        assert time.monotonic() < deadline_s
        time.sleep(0.001)


def test_a_frame_repeats_at_its_period_and_takes_new_values_until_stopped():
    sent = []
    sender = Sender(lambda frame: sent.append((time.perf_counter(), frame)))
    sender.repeat("a", A, 0.02)
    time.sleep(0.5)
    sender.repeat("a", B, 0.02)
    wait_until(lambda: sent[-1][1] == B)
    sender.stop("a")
    time.sleep(0.03)
    count = len(sent)
    time.sleep(0.06)
    assert len(sent) == count == sender.counts["a"]
    # Loose: a busy test machine is late now and then, but the average must hold.
    average_s = (sent[-1][0] - sent[0][0]) / (count - 1)
    assert 0.019 < average_s < 0.024
    sender.close()


def test_missed_frames_are_skipped_rather_than_sent_in_a_burst():
    sent, blocked = [], threading.Event()

    def send(frame):
        sent.append(time.perf_counter())
        if len(sent) == 1:
            blocked.wait(0.3)

    sender = Sender(send)
    sender.repeat("a", A, 0.02)
    time.sleep(0.4)
    sender.close()
    assert len(sent) <= 8


def test_a_refused_frame_is_reported_and_the_next_ones_still_go():
    sent = []

    def send(frame):
        if frame is A:
            raise SendError("No.")
        sent.append(frame)

    sender = Sender(send)
    sender.send_once("a", A)
    sender.send_once("b", B)
    wait_until(lambda: sent)
    assert sender.problem == "No." and sender.counts == {"b": 1}
    sender.close()


def test_nothing_is_sent_after_closing():
    sent = []
    sender = Sender(sent.append)
    sender.repeat("a", A, 0.001)
    wait_until(lambda: sent)
    sender.close()
    count = len(sent)
    time.sleep(0.02)
    assert len(sent) == count


def test_a_load_keeps_its_pace_leaves_repeats_alone_and_stops():
    sent = []
    sender = Sender(sent.append)
    sender.repeat("a", A, 0.02)
    sender.start_load(lambda: B, lambda frame: 0.001)
    time.sleep(0.5)
    sender.stop_load()
    time.sleep(0.02)
    load_count, repeat_count = sent.count(B), sent.count(A)
    assert 350 < load_count <= 560 and repeat_count >= 20
    time.sleep(0.06)
    assert sent.count(B) == load_count and sent.count(A) > repeat_count
    sender.close()


def test_a_load_waits_while_the_bus_is_behind():
    sent = []
    sender = Sender(sent.append, waiting_count=lambda: len(sent))
    sender.start_load(lambda: B, lambda frame: 0.0001)
    time.sleep(0.1)
    assert len(sent) == MAX_WAITING
    sender.close()


def test_a_repeat_can_make_a_new_frame_each_time_and_survives_a_broken_one():
    sent, values = [], iter(range(5))
    sender = Sender(sent.append)
    sender.repeat("a", lambda: Frame(0, 1, bytes([next(values)]), 1), 0.002)
    wait_until(lambda: sender.problem)
    assert [frame.data[0] for frame in sent] == [0, 1, 2, 3, 4]
    sender.send_once("b", B)
    wait_until(lambda: sent[-1] == B)
    sender.close()
