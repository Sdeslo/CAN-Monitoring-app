# CAN-Monitoring-app

Desktop app to monitor, send, decode and plot CAN traffic, with a database editor, in the spirit of
Kvaser CanKing. Personal use, Windows and Linux. Level: Project. Phase: exploring.
This repository is public: no databases, recordings or names from work.

## Steps (approved by the user, 2026-12-19; reordered 2026-12-20 while the hardware is on order)
Done: monitor, database editor, log viewer (MF4/MDF, added by the user 2026-12-20), DBC decoding in
the monitor, live plots, send, device settings (termination and firmware update, added by the user
2026-12-25), recording to a log (user, 2026-12-25). Next: saving the send list, replay, packaging. Out for now: LIN, J1939, scripting. Kvaser and PEAK support added 2026-12-22 (user); SocketCAN and
GVRET adapters are not supported.

## Decisions
- Python with PySide6 (user, 2026-12-19). `prototype/ui_load_test.py` kept up with a full bus while
  decoding and plotting; CAN FD used a whole CPU core. Revisit if FD at full load matters and moving
  the reader to its own process isn't enough. Delete the prototype once step 5 replaces it.
- Own SLCAN driver instead of python-can (Claude, 2026-12-19): python-can ignores the adapter's
  error replies, so a refused bitrate goes unnoticed, and it has no loopback.
- Kvaser and PEAK go through python-can (Claude, 2026-12-22), at least 4.7: older versions ignore
  `listen_only` and would drive the bus. `buses/vendor.py` checks what python-can lets pass: the
  bitrate the Kvaser channel really has, and whether it can be silent. Tested on Kvaser's virtual
  channels, which `tests/test_vendor.py` uses when the driver is installed. A real Leaf Light v2
  opens at every bitrate, but has not read a real bus yet; no PEAK adapter has been tried.
- cantools reads and writes DBC files (Claude, 2026-12-20): a made-up file with comments,
  attributes, value tables, multiplexing, signal groups and environment variables came back
  complete, while canmatrix dropped the version and the database comment. The editor edits
  cantools' objects directly. `tests/data/sample.dbc` is the round-trip check: add to it when a
  DBC feature matters.
- The editor refuses values a DBC file can't hold and warns about the rest (checks.py), so that
  files made elsewhere still open. The first save over an opened file keeps a `.bak` copy.
- Logs: asammdf reads MF4/MDF and pyqtgraph plots (Claude, 2026-12-20). Raw CAN frames are decoded
  by `logs/mdf_log.py` with numpy, from the editor's cantools database and `signal_bits`, not by
  asammdf's `extract_bus_logging`, which needs canmatrix or a saved file, so unsaved edits wouldn't
  show. `tests/test_logs.py` checks it against cantools frame by frame; 1M frames take about 1 s.
  Test logs are made up by `tests/conftest.py`: never commit a real recording.
- Look (user, 2026-12-22): sidebar, light or dark like the system, all in `ui/theme.py`, on Qt's
  Fusion style so that Windows and Linux match. No theme package: Qt's own style sheets are enough.
  Colours come from the palette or `set_kind`, not from the screens. The monitor's table cells get no
  style sheet rule, because they repaint 25 times a second.
- The monitor and the Log viewer each decode with the editor's open database, unsaved edits
  included, or with a DBC file of their own (user, 2026-12-22). The monitor does it
  in `database/live.py` (Claude, 2026-12-22) and only for the lines on screen. Not cantools' decoding, which gives nothing
  for an unexpected multiplexer value; `tests/test_live.py` checks it against cantools.
  In an expanded line, a multiplexed signal keeps its last value, since it is not in every frame.
- The monitor's lower part shows live graphs or every frame (user, 2026-12-22): the frame list stays
  because it is the only place that shows the order of frames. `ui/graphs.py` holds what the live
  graphs and the Log viewer share. Live graphs use 1-pixel lines: wider ones took a whole CPU core.
  Both can draw every signal on one graph (user, 2026-12-27), on one axis and as plain numbers.
- Send tab (user, 2026-12-23): nothing goes out without a click, disconnecting ends every repeat, and
  listen-only never sends: `can_send` is checked in the bus, not only on screen. A frame to send is
  its ID and bytes; signals are only a view of them, so raw and DBC messages work the same.
  `core/sender.py` keeps time on its own thread (Claude, 2026-12-23; measured on Kvaser's virtual
  channels: within 2.5 ms of a 5 ms period). Frames come back from the bus marked `is_sent`:
  Kvaser and PEAK confirm each one, our adapter only reports those it gives up on. Unconfirmed
  frames are dropped after 0.5 s, so that they don't all go out late. PEAK's way of dropping them is
  untried. Not included: counters and checksums, until a device needs them.
- Load test (user, 2026-12-23): random frames at a chosen share of the bus time, from the same sender
  as the repeats, which go first. `core/bus_load.py` calculates how long a frame lasts, stuff bits
  included; the Monitor's bus load uses it too. Default IDs are high, so that a bus's own messages
  win arbitration, and starting on anything but the simulated bus asks first: devices act on random
  data. Kvaser's virtual channels use a whole CPU core under load, inside the driver.
- Recording (user, 2026-12-25): the bus thread writes every frame to a nameless temporary file
  (`core/recording.py`) and the format is chosen when saving, so one recording can be saved raw and
  decoded. The cost: a crash of the app loses a recording that was not saved. `logs/export.py`
  writes MF4 and CSV itself, in chunks so that long recordings fit in memory; ASC and BLF go through
  python-can. Raw MF4 uses the ASAM bus logging names; `tests/test_recording.py` reads the files
  back with python-can.
- Timestamps (user, 2026-12-25): the app turns on the adapter's `Z1` timestamps (1 ms) at every
  connection, and firmware that refuses them gets the PC's times. `AdapterClock` in `buses/slcan.py`
  corrects the offset to the PC's clock by at most 0.02 %, so that the time between frames stays
  right. Sent frames keep the PC's time: the adapter doesn't confirm them. Not yet tried on a board.
- Device settings (user, 2026-12-25), for our own adapter only. The termination can't be read back, so
  the tab says when it was last switched, not what it is. The adapter answers every error with the
  same `\a`, so `buses/slcan.py` puts the command between two `V` to know which one was refused.
- Firmware updates go through ST's STM32CubeProgrammer (Claude, 2026-12-25), not dfu-util or a USB
  library: on Windows the chip's bootloader needs ST's driver, which comes with it.
  `buses/firmware_update.py` refuses files that write outside the program memory (option bytes and
  one-time memory can be permanent), other chips, and more than one board in update mode. Never
  loosen these. Not yet tried on a real board: its messages come from the tool's own text files.
- The protocol contract is `Firmware/app/slcan.h` in Sdeslo/CAN-USB-adapter. A change there changes
  `buses/slcan.py` too.

## Layout rules
- `core/`, `buses/`, `database/` and `logs/` never import Qt. Only `buses/` talks to adapters.
- The window refreshes on a timer from `Traffic`, never once per frame: that is what keeps it smooth.

## Check
`uv run ruff check .`, `uv run ruff format --check .`, `uv run pytest -q`

Update this file in the same change as any decision it records.
