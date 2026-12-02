# Fixtures

Nothing here was captured from a device yet. The tests use output written to follow
`dfu-util` 0.11's source code (`tests/fake_dfu_util.py`), which is close but not proof.

To capture real output, put a flight controller in DFU mode and run:

```bash
tools/capture_fixtures.sh
```

It only lists the device and reads 1 KiB of flash back; it never writes. The output lands
in a `captured-<date>` folder here. The output of a real write (erase and download progress,
and the status error after the restart request) is in the log fpv-flasher writes for every
flash, under `~/.local/state/fpv-flasher/logs/`.

Captured listings contain the device's USB serial number.
