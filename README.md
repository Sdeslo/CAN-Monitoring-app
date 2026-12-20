# CAN Monitor

Watch CAN and CAN FD traffic on Windows and Linux, with the
[CAN-USB-adapter](https://github.com/Sdeslo/CAN-USB-adapter) or a simulated bus.

With [uv](https://docs.astral.sh/uv/) installed:

```
uv run can-monitor
```

On Linux, your user needs access to serial ports (on Debian and Ubuntu, the `dialout` group).
