from dataclasses import dataclass

from cantools.database.can import Database, Message, Signal

from can_monitor.database.fields import MAX_SIGNAL_BITS
from can_monitor.database.layout import can_share_bits, signal_bits

MAX_STANDARD_ID = 0x7FF
CLASSIC_MAX_BYTES = 8
FLOAT_BITS = (32, 64)


@dataclass(frozen=True)
class Problem:
    text: str
    message: Message
    signal: Signal | None = None


def find_problems(database: Database) -> list[Problem]:
    problems = []
    seen_ids: dict[tuple[bool, int], Message] = {}
    seen_names: dict[str, Message] = {}
    node_names = {node.name for node in database.nodes}
    for message in database.messages:
        key = (message.is_extended_frame, message.frame_id)
        if key in seen_ids:
            problems.append(Problem(f"Same ID as {seen_ids[key].name}.", message))
        seen_ids.setdefault(key, message)
        if message.name in seen_names:
            problems.append(Problem("Another message has the same name.", message))
        seen_names.setdefault(message.name, message)
        if not message.is_extended_frame and message.frame_id > MAX_STANDARD_ID:
            problems.append(Problem("The ID needs 29 bits: mark the message Ext.", message))
        if not message.is_fd and message.length > CLASSIC_MAX_BYTES:
            problems.append(Problem("Over 8 bytes needs CAN FD: mark the message FD.", message))
        problems += [
            Problem(f"The sender {name} is not a node of the database.", message)
            for name in message.senders
            if name not in node_names
        ]
        problems += _signal_problems(message, node_names)
    return problems


def _signal_problems(message: Message, node_names: set[str]) -> list[Problem]:
    problems = []
    size_bits = 8 * message.length
    bits = {}
    names = set()
    for signal in message.signals:

        def report(text: str, signal: Signal = signal) -> None:
            problems.append(Problem(text, message, signal))

        if signal.name in names:
            report("Another signal of this message has the same name.")
        names.add(signal.name)
        bits[signal.name] = signal_bits(signal)
        if any(not 0 <= bit < size_bits for bit in bits[signal.name]):
            report(f"Goes past the end of the {message.length}-byte message.")
        if signal.length > MAX_SIGNAL_BITS:
            report("Longer than 64 bits.")
        if signal.is_float and signal.length not in FLOAT_BITS:
            report("A float signal must have 32 or 64 bits.")
        report_range = _range_problem(signal)
        if report_range:
            report(report_range)
        for name in signal.receivers or []:
            if name not in node_names:
                report(f"The receiver {name} is not a node of the database.")

    multiplexers = {s.name: s for s in message.signals if s.is_multiplexer}
    for signal in message.signals:
        multiplexer = multiplexers.get(signal.multiplexer_signal)
        if multiplexer and signal.multiplexer_ids:
            highest = 2**multiplexer.length - 1
            if max(signal.multiplexer_ids) > highest:
                problems.append(
                    Problem(
                        f"{multiplexer.name} has {multiplexer.length} bits: it can't hold "
                        f"{max(signal.multiplexer_ids)}.",
                        message,
                        signal,
                    )
                )
        elif signal.multiplexer_ids and multiplexer is None:
            problems.append(Problem("Its multiplexer is missing.", message, signal))

    for i, a in enumerate(message.signals):
        for b in message.signals[i + 1 :]:
            if not can_share_bits(a, b) and set(bits[a.name]) & set(bits[b.name]):
                problems.append(Problem(f"Uses the same bits as {b.name}.", message, a))
    return problems


def _range_problem(signal: Signal) -> str | None:
    low, high = signal.minimum, signal.maximum
    if low is None or high is None or (low == 0 and high == 0):
        return None  # DBC files write [0|0] for "no range given".
    if low > high:
        return "The minimum is above the maximum."
    if signal.is_float:
        return None
    raw_low = -(2 ** (signal.length - 1)) if signal.is_signed else 0
    raw_high = 2 ** (signal.length - 1) - 1 if signal.is_signed else 2**signal.length - 1
    ends = sorted(raw * signal.scale + signal.offset for raw in (raw_low, raw_high))
    tolerance = abs(signal.scale) / 2
    if low < ends[0] - tolerance or high > ends[1] + tolerance:
        return f"The range can't be reached with {signal.length} bits: {ends[0]:g} to {ends[1]:g}."
    return None
