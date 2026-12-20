"""Where signals sit in a message, in DBC bit numbering: bit 0 is the lowest bit of byte 0."""

from cantools.database.can import Message, Signal


def signal_bits(signal: Signal) -> list[int]:
    """The bits a signal covers, from its start bit. Motorola (big endian) signals start at their
    most significant bit and continue into the next byte's bit 7."""
    if signal.byte_order == "little_endian":
        return list(range(signal.start, signal.start + signal.length))
    bits = []
    position = signal.start
    for _ in range(signal.length):
        bits.append(position)
        position = position + 15 if position % 8 == 0 else position - 1
    return bits


def can_share_bits(a: Signal, b: Signal) -> bool:
    """Multiplexed signals may use the same bits when the multiplexer never selects both."""
    if a.multiplexer_ids is None or b.multiplexer_ids is None:
        return False
    if a.multiplexer_signal != b.multiplexer_signal:
        return False
    return not set(a.multiplexer_ids) & set(b.multiplexer_ids)


def uses_extended_multiplexing(message: Message) -> bool:
    """Several multiplexers, or one that is itself multiplexed (DBC SG_MUL_VAL_)."""
    multiplexers = [s for s in message.signals if s.is_multiplexer]
    return len(multiplexers) > 1 or any(s.multiplexer_ids for s in multiplexers)


def multiplexer_values(message: Message) -> list[int]:
    return sorted({value for s in message.signals for value in s.multiplexer_ids or []})


def first_free_bit(signals: list[Signal], length_bits: int) -> int:
    used = {bit for signal in signals for bit in signal_bits(signal)}
    return next((bit for bit in range(length_bits) if bit not in used), 0)
