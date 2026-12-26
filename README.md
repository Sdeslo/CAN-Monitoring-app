# CAN Monitor

Watch and send CAN and CAN FD traffic on Windows and Linux, with the
[CAN-USB-adapter](https://github.com/Sdeslo/CAN-USB-adapter), a Kvaser or PEAK adapter, or a
simulated bus. Kvaser and PEAK adapters need the manufacturer's driver, and are not yet tested on a
real bus.

With [uv](https://docs.astral.sh/uv/) installed:

```
uv run can-monitor
```

On Linux, your user needs access to serial ports (on Debian and Ubuntu, the `dialout` group).

The Monitor can record the traffic and save it as MF4, CSV, ASC or BLF, raw or, for MF4 and CSV,
decoded with a DBC file.

Updating the CAN-USB-adapter's firmware from the app needs ST's
[STM32CubeProgrammer](https://www.st.com/en/development-tools/stm32cubeprog.html), and on Linux its
udev rules too. This is not yet tested on a real adapter.
