import pytest

from can_monitor.core.frame import Frame
from can_monitor.core.id_filter import parse_id_filter
from can_monitor.core.traffic import TRACE_MAX_FRAMES, Traffic


def test_a_filter_accepts_single_ids_and_ranges():
    id_filter = parse_id_filter("123, 200-2ff")
    assert [i for i in (0x122, 0x123, 0x1FF, 0x200, 0x2FF, 0x300) if id_filter.accepts(i)] == [
        0x123,
        0x200,
        0x2FF,
    ]


def test_an_empty_filter_accepts_everything():
    assert parse_id_filter("  ").accepts(0x7FF)


@pytest.mark.parametrize("text", ["xyz", "200-100", "1-", "20000000", "-5"])
def test_an_invalid_filter_is_refused(text):
    with pytest.raises(ValueError):
        parse_id_filter(text)


def test_frames_since_returns_only_what_is_new():
    traffic = Traffic()
    traffic.add([Frame(0, 1, b"", 0)])
    _, total = traffic.frames_since(0)
    traffic.add([Frame(1, 2, b"", 0), Frame(2, 3, b"", 0)])
    frames, _ = traffic.frames_since(total)
    assert [frame.can_id for frame in frames] == [2, 3]


def test_the_trace_is_bounded_and_keeps_the_newest():
    traffic = Traffic()
    traffic.add(Frame(i, i, b"", 0) for i in range(TRACE_MAX_FRAMES + 5))
    frames, _ = traffic.frames_since(0)
    assert len(frames) == TRACE_MAX_FRAMES
    assert frames[-1].can_id == TRACE_MAX_FRAMES + 4


def test_the_same_number_as_standard_and_extended_id_are_two_messages():
    traffic = Traffic()
    traffic.add([Frame(0, 1, b"", 0), Frame(0, 1, b"", 0, is_extended=True), Frame(1, 1, b"", 0)])
    assert [(s.latest.is_extended, s.count) for s in traffic.summaries()] == [(False, 2), (True, 1)]
