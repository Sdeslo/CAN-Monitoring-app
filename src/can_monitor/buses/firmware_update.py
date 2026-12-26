"""New firmware for our own adapter, written over USB by ST's STM32CubeProgrammer.

The chip's built-in bootloader does the work and can't be overwritten, so an adapter whose update
failed can always be updated again.
"""

import contextlib
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from can_monitor.buses.slcan import adapter_port_names, restart_in_update_mode

FLASH_START = 0x0800_0000
FLASH_BYTES = 512 * 1024
RAM_START = 0x2000_0000
RAM_BYTES = 128 * 1024
CHIP_ID = 0x469  # STM32G47x and G48x
FILE_SUFFIXES = (".elf", ".bin")
ELF_ARM = 40
ELF_LOAD = 1

PROGRAMMER = "STM32_Programmer_CLI"
PROGRAMMER_PAGE = "https://www.st.com/en/development-tools/stm32cubeprog.html"
QUERY_TIMEOUT_S = 30
WRITE_TIMEOUT_S = 180
UPDATE_MODE_TIMEOUT_S = 20
RETURN_TIMEOUT_S = 10
POLL_PERIOD_S = 0.5


class UpdateError(Exception):
    """The message is shown to the user."""


@dataclass(frozen=True)
class Firmware:
    """Kept in memory, so that what is written is what was checked, even if the file changes."""

    path: Path
    content: bytes
    modified_s: float


def read_firmware(path: Path) -> Firmware:
    """Raises UpdateError if the file can't run on the adapter's chip."""
    try:
        content = path.read_bytes()
        modified_s = path.stat().st_mtime
    except OSError as error:
        raise UpdateError(f"{path.name} can't be read: {error.strerror}.") from error
    if path.suffix.lower() == ".elf":
        start = _elf_flash_start(content)
    elif path.suffix.lower() == ".bin":
        if len(content) > FLASH_BYTES:
            raise UpdateError("This file is larger than the adapter's memory.")
        start = content
    else:
        raise UpdateError("Choose an .elf or .bin file.")
    if not _is_vector_table(start):
        raise UpdateError("This file is not firmware for the adapter's chip.")
    return Firmware(path, content, modified_s)


def _elf_flash_start(content: bytes) -> bytes:
    """What the file puts at the start of the flash memory."""
    start = b""
    try:
        if content[:6] != b"\x7fELF\x01\x01" or struct.unpack_from("<H", content, 18)[0] != ELF_ARM:
            raise UpdateError("This file is not firmware for the adapter's chip.")
        (table,) = struct.unpack_from("<I", content, 28)
        entry_bytes, count = struct.unpack_from("<HH", content, 42)
        for i in range(count):
            kind, offset, _, address, length = struct.unpack_from(
                "<5I", content, table + i * entry_bytes
            )
            if kind != ELF_LOAD or length == 0:
                continue
            # Outside are the option bytes and the one-time memory, where a write can be permanent.
            if not FLASH_START <= address <= address + length <= FLASH_START + FLASH_BYTES:
                raise UpdateError("This file writes outside the adapter's program memory.")
            if address == FLASH_START:
                start = content[offset : offset + length]
    except struct.error:
        raise UpdateError("This file is damaged.") from None
    return start


def _is_vector_table(start: bytes) -> bool:
    """A program starts with its stack address in RAM, then the address of its code in flash."""
    if len(start) < 8:
        return False
    stack, code = struct.unpack_from("<II", start)
    return (
        RAM_START < stack <= RAM_START + RAM_BYTES
        and FLASH_START <= code < FLASH_START + FLASH_BYTES
        and code % 2 == 1
    )


def find_programmer() -> Path | None:
    if found := shutil.which(PROGRAMMER):
        return Path(found)
    if sys.platform == "win32":
        name = f"{PROGRAMMER}.exe"
        roots = [
            Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "STMicroelectronics",
            Path(os.environ.get("LOCALAPPDATA", "")) / "stm32cube/bundles/programmer",
        ]
    else:
        name = PROGRAMMER
        roots = [Path.home() / "STMicroelectronics", Path("/opt/st")]
    for root in roots:
        for pattern in (f"*/bin/{name}", f"*/STM32CubeProgrammer/bin/{name}"):
            if found := sorted(root.glob(pattern)):
                return found[-1]
    return None


def find_boards(programmer: Path) -> list[str]:
    """The boards already in update mode, as the programmer names them. Changes nothing."""
    text = _run(programmer, "-l", "usb")[1]
    return re.findall(r"Device Index\s*:\s*(USB\d+)", text, re.IGNORECASE)


def update_firmware(
    programmer: Path, firmware: Firmware, port_name: str | None, report: Callable[[str], None]
) -> bool:
    """Writes the firmware to the adapter on this port or, without one, to the board already in
    update mode. True if the adapter came back by itself. Raises UpdateError or BusError."""
    boards = find_boards(programmer)
    if port_name:
        if boards:
            raise UpdateError(
                "Another board is in update mode. Unplug it, so that it isn't updated instead."
            )
        report("Restarting the adapter in update mode…")
        restart_in_update_mode(port_name)
        boards = _wait_for_boards(programmer)
    if len(boards) != 1:
        raise UpdateError(
            "Several boards are in update mode. Unplug the others and try again."
            if boards
            else "No board is in update mode any more."
        )
    connect = ("-c", f"port={boards[0]}")
    _check_chip(_run(programmer, *connect)[1])

    report("Writing and checking the new firmware. Don't unplug the adapter…")
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / f"firmware{firmware.path.suffix.lower()}"
        copy.write_bytes(firmware.content)
        address = () if copy.suffix == ".elf" else (f"{FLASH_START:#010x}",)
        code, text = _run(
            programmer, *connect, "-w", str(copy), *address, "-v", timeout_s=WRITE_TIMEOUT_S
        )
    if code != 0 or "Download verified successfully" not in text:
        raise UpdateError(
            "The new firmware was not written completely. The adapter stays in update mode: "
            f"try again.{_last_error(text)}"
        )

    report("Starting the new firmware…")
    ports_before = adapter_port_names()
    # Its result says little: ST's tool reports a success even when the board doesn't start.
    with contextlib.suppress(UpdateError):
        _run(programmer, *connect, "-s", f"{FLASH_START:#010x}")
    deadline_s = time.monotonic() + RETURN_TIMEOUT_S
    while time.monotonic() < deadline_s:
        if adapter_port_names() - ports_before:
            return True
        time.sleep(POLL_PERIOD_S)
    return False


def _wait_for_boards(programmer: Path) -> list[str]:
    deadline_s = time.monotonic() + UPDATE_MODE_TIMEOUT_S
    while time.monotonic() < deadline_s:
        if boards := find_boards(programmer):
            return boards
        time.sleep(POLL_PERIOD_S)
    help_text = (
        "The driver may be missing: it comes with STM32CubeProgrammer."
        if sys.platform == "win32"
        else "Your user may lack access to it: install the udev rules of STM32CubeProgrammer."
    )
    raise UpdateError(
        f"The adapter did not appear in update mode. {help_text} Its firmware is unchanged: "
        "unplug it and plug it back in to use it."
    )


def _check_chip(text: str) -> None:
    found = re.search(r"Device ID\s*:\s*0x([0-9A-Fa-f]+)", text)
    if not found:
        raise UpdateError(f"The board in update mode does not answer.{_last_error(text)}")
    if int(found[1], 16) != CHIP_ID:
        raise UpdateError(
            f"The board in update mode is not the adapter: its chip is 0x{found[1]}, not "
            f"{CHIP_ID:#x}. Nothing was written."
        )


def _last_error(text: str) -> str:
    errors = re.findall(r"Error:\s*(.+)", text)
    return f"\nSTM32CubeProgrammer: {errors[-1].strip()}" if errors else ""


def _run(programmer: Path, *arguments: str, timeout_s: float = QUERY_TIMEOUT_S) -> tuple[int, str]:
    try:
        result = subprocess.run(
            [str(programmer), *arguments],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout_s,
            # Without it, a console window flashes on the screen.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise UpdateError(
            "STM32CubeProgrammer took too long and was stopped. Try again."
        ) from error
    except OSError as error:
        raise UpdateError(f"STM32CubeProgrammer can't be started: {error}.") from error
    text = result.stdout.decode("utf-8", errors="replace")
    return result.returncode, re.sub(r"\x1b\[[0-9;]*m", "", text)
