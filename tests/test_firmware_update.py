import struct
from pathlib import Path

import pytest

from can_monitor.buses import firmware_update
from can_monitor.buses.firmware_update import UpdateError, read_firmware, update_firmware

VECTORS = struct.pack("<II", 0x2002_0000, 0x0800_0101)
PROGRAMMER = Path("programmer")


def make_elf(address: int = 0x0800_0000, data: bytes = VECTORS + bytes(56)) -> bytes:
    header = b"\x7fELF\x01\x01".ljust(16, b"\0")
    header += struct.pack("<HHIIIIIHHHHHH", 2, 40, 1, address, 52, 0, 0, 52, 32, 1, 0, 0, 0)
    return header + struct.pack("<8I", 1, 84, address, address, len(data), len(data), 5, 4) + data


@pytest.mark.parametrize(
    ("name", "content"), [("f.elf", make_elf()), ("f.bin", VECTORS + bytes(56))]
)
def test_firmware_for_the_chip_is_accepted(tmp_path, name, content):
    path = tmp_path / name
    path.write_bytes(content)
    assert read_firmware(path).content == content


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("notes.txt", VECTORS),
        ("empty.bin", b""),
        ("text.bin", b"This is not firmware at all."),
        ("large.bin", VECTORS + bytes(512 * 1024)),
        ("other.elf", b"\x7fELF\x02\x01" + bytes(60)),
        ("cut.elf", make_elf()[:60]),
        ("elsewhere.elf", make_elf(0x0800_4000)),
        ("option_bytes.elf", make_elf(0x1FFF_7800)),
        ("one_time_memory.elf", make_elf(0x1FFF_7000)),
        ("too_far.elf", make_elf(0x0807_FFF0)),
    ],
)
def test_any_other_file_is_refused(tmp_path, name, content):
    path = tmp_path / name
    path.write_bytes(content)
    with pytest.raises(UpdateError):
        read_firmware(path)


class FakeProgrammer:
    """Prints what STM32CubeProgrammer 2.23 has in its message list. Not a recording: no board
    was there to make one."""

    def __init__(self, monkeypatch, boards: int = 0, chip: str = "0x0469", verifies: bool = True):
        self.boards = boards
        self.written: list[bytes] = []
        self.commands: list[tuple[str, ...]] = []
        self._chip = chip
        self._verifies = verifies
        self.restarted: list[str] = []
        self.is_back = False
        self.comes_back = True
        monkeypatch.setattr(firmware_update, "_run", self._run)
        monkeypatch.setattr(firmware_update, "restart_in_update_mode", self._restart)
        monkeypatch.setattr(
            firmware_update, "adapter_port_names", lambda: {"COM5"} if self.is_back else set()
        )
        monkeypatch.setattr(firmware_update, "POLL_PERIOD_S", 0.001)
        monkeypatch.setattr(firmware_update, "UPDATE_MODE_TIMEOUT_S", 0.05)
        monkeypatch.setattr(firmware_update, "RETURN_TIMEOUT_S", 0.05)

    def _restart(self, port_name: str) -> None:
        self.restarted.append(port_name)
        self.boards += 1

    def _run(self, programmer: Path, *arguments: str, timeout_s: float = 0) -> tuple[int, str]:
        self.commands.append(arguments)
        if arguments[0] == "-l":
            lines = [f"  Device Index           : USB{i + 1}" for i in range(self.boards)]
            return 0, "\n".join(lines) or "No STM32 device in DFU mode connected"
        if "-w" in arguments:
            self.written.append(Path(arguments[arguments.index("-w") + 1]).read_bytes())
            if not self._verifies:
                return 1, "Error: Download verification failed"
            return 0, "Download verified successfully"
        if "-s" in arguments:
            self.is_back = self.comes_back
        return 0, f"Device ID   : {self._chip}"


@pytest.fixture
def firmware(tmp_path):
    path = tmp_path / "new.elf"
    path.write_bytes(make_elf())
    return read_firmware(path)


def test_the_adapter_restarts_and_gets_exactly_the_file_that_was_checked(monkeypatch, firmware):
    programmer = FakeProgrammer(monkeypatch)
    firmware.path.write_bytes(b"rebuilt meanwhile")
    assert update_firmware(PROGRAMMER, firmware, "COM5", lambda _: None)
    assert programmer.restarted == ["COM5"]
    assert programmer.written == [make_elf()]


def test_a_board_already_in_update_mode_can_be_repaired(monkeypatch, firmware):
    programmer = FakeProgrammer(monkeypatch, boards=1)
    programmer.comes_back = False
    assert not update_firmware(PROGRAMMER, firmware, None, lambda _: None)
    assert programmer.restarted == []
    assert len(programmer.written) == 1


@pytest.mark.parametrize(
    ("boards", "port_name", "chip"),
    [(1, "COM5", "0x0469"), (2, None, "0x0469"), (0, None, "0x0469"), (1, None, "0x0467")],
    ids=["another board besides the adapter", "two boards", "no board", "another chip"],
)
def test_nothing_is_written_unless_the_board_is_surely_the_adapter(
    monkeypatch, firmware, boards, port_name, chip
):
    programmer = FakeProgrammer(monkeypatch, boards, chip)
    with pytest.raises(UpdateError):
        update_firmware(PROGRAMMER, firmware, port_name, lambda _: None)
    assert programmer.written == [] and programmer.restarted == []


def test_a_write_that_was_not_verified_is_a_failure(monkeypatch, firmware):
    programmer = FakeProgrammer(monkeypatch, verifies=False)
    with pytest.raises(UpdateError, match="verification failed"):
        update_firmware(PROGRAMMER, firmware, "COM5", lambda _: None)
    assert not any("-s" in command for command in programmer.commands)
