# CAN-Monitoring-app

Desktop app to monitor, send, decode and plot CAN traffic, with a database editor, in the spirit of
Kvaser CanKing. Personal use, Windows and Linux. Level: Project. Phase: exploring.
This repository is public: no databases, recordings or names from work.

## Steps (approved by the user, 2026-12-19; reordered 2026-12-20 while the hardware is on order)
Done: monitor, database editor, log viewer (MF4/MDF, added by the user 2026-12-20). Next: DBC
decoding in the monitor, then send, log and replay, live plots, packaging. Out for now: LIN, J1939, scripting, firmware update.

## Decisions
- Python with PySide6 (user, 2026-12-19). `prototype/ui_load_test.py` kept up with a full bus while
  decoding and plotting; CAN FD used a whole CPU core. Revisit if FD at full load matters and moving
  the reader to its own process isn't enough. Delete the prototype once step 5 replaces it.
- Own SLCAN driver instead of python-can (Claude, 2026-12-19): python-can ignores the adapter's
  error replies, so a refused bitrate goes unnoticed, and it has no loopback. Add python-can behind
  `buses/bus.py` if Kvaser or PEAK support is wanted.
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
- The protocol contract is `Firmware/app/slcan.h` in Sdeslo/CAN-USB-adapter. A change there changes
  `buses/slcan.py` too.

## Layout rules
- `core/`, `buses/`, `database/` and `logs/` never import Qt. Only `buses/` talks to adapters.
- The window refreshes on a timer from `Traffic`, never once per frame: that is what keeps it smooth.

## Check
`uv run ruff check .`, `uv run ruff format --check .`, `uv run pytest -q`

Update this file in the same change as any decision it records.
