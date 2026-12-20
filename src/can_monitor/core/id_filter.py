from dataclasses import dataclass

MAX_CAN_ID = 0x1FFF_FFFF


@dataclass(frozen=True)
class IdFilter:
    """Inclusive ID ranges. With no range, every ID passes."""

    ranges: tuple[tuple[int, int], ...] = ()

    def accepts(self, can_id: int) -> bool:
        return not self.ranges or any(low <= can_id <= high for low, high in self.ranges)


def parse_id_filter(text: str) -> IdFilter:
    """Reads hex IDs and ranges such as "123, 200-2FF". Raises ValueError with a readable reason."""
    ranges = []
    for part in filter(None, (p.strip() for p in text.split(","))):
        low_text, dash, high_text = part.partition("-")
        low = _parse_id(low_text)
        high = _parse_id(high_text) if dash else low
        if low > high:
            raise ValueError(f"The range {part} is reversed.")
        ranges.append((low, high))
    return IdFilter(tuple(ranges))


def _parse_id(text: str) -> int:
    try:
        can_id = int(text.strip(), 16)
    except ValueError:
        raise ValueError(f'"{text.strip()}" is not a hexadecimal ID.') from None
    if not 0 <= can_id <= MAX_CAN_ID:
        raise ValueError(f"{text.strip()} is larger than a 29-bit ID.")
    return can_id
