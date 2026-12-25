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
