# Board profiles

A profile adds human-facing notes for one board. fpv-flasher works the same with or without one.

Profiles are matched on the **board name the flight controller reports** (shown by `fpv-flasher detect`), never on the drone's product name.

## Where they live

- Built in: `src/fpv_flasher/profiles/*.toml`
- Yours: `~/.config/fpv-flasher/profiles/*.toml` (these override built-in ones for the same board)

## Format

```toml
board = "MYBOARD_V2"              # required: exactly what the flight controller reports
name = "My drone (2025 version)"  # shown in the flash plan
dfu_instructions = "Hold the button next to the USB port while plugging in."

notes = [
    "Shown by `fpv-flasher detect`.",
]

# Shown in the flash plan. With firmware_target, only when the firmware file is for that target.
[[warnings]]
firmware_target = "MYBOARD_V3"
text = "V3 firmware has a different gyro; check the gyro after flashing."
```

## What a profile cannot do

A profile cannot set an address, a flash size, USB IDs, an interface or a serial number, and it cannot choose or override the target. Those always come from the device and the firmware file. Any other key in the file is ignored.
