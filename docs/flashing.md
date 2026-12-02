# Flashing a flight controller

This replaces the manual steps in `betaflight_linux_flashing_howto_ubuntu26.pdf`. Two things in that document are wrong and should not be followed:

- **Passing the `.hex` to `dfu-util`.** `dfu-util` does not read HEX files; it writes the text of the file into flash.
- **Converting with `objcopy -O binary`.** A Betaflight HEX has two blocks with unused flash between them, and Betaflight keeps your settings there. `objcopy` fills that space with zeros, so flashing the result wipes the settings.

fpv-flasher reads the HEX itself and writes each block separately.

## Before you start

- Remove the propellers.
- Close Betaflight Configurator.
- Have the right firmware file for your board. `fpv-flasher detect` shows the board name the flight controller reports; the firmware file name should contain the same name.
- Know how to enter DFU mode by hand (hold BOOT while plugging in). A failed flash cannot brick the board: the DFU bootloader is built into the chip.

## 1. Try it without changing anything

```bash
fpv-flasher flash --file firmware.hex --dry-run
```

This runs every check that is possible without restarting the flight controller and prints the report. Fix anything marked FAIL.

## 2. Flash

```bash
fpv-flasher flash --file firmware.hex
```

What happens, and where you are asked:

1. **Checks before DFU.** If all pass, your settings are saved (`version` and `diff all`) and the saved files are re-read from disk.
2. **You confirm the restart into DFU mode.** Betaflight is restarted automatically; with other firmware you are told to enter DFU mode by hand.
3. **Checks in DFU.** The device's memory layout is read and compared with the file.
4. **The flash plan.** It lists the device, the blocks and addresses, the exact ranges that will be erased, and the exact `dfu-util` commands.
5. **You type `FLASH`.** If you started in DFU mode there is no identity check and no backup, and the phrase is `FLASH WITHOUT BACKUP`.
6. **Writing.** Do not unplug. Ctrl-C once only warns; twice within 5 seconds stops the transfer and leaves incomplete firmware.
7. **Restart and check.** The tool waits for the flight controller and reads back what it reports.

## 3. Read the result

| Result | What to do |
|---|---|
| `FLASH_SUCCESS` | Go through the checklist it prints |
| `WRITTEN_IDENTITY_UNVERIFIED` | Same version as before, and the file does not carry the build key the flight controller reports. For certainty, flash with `--readback` |
| `WRITTEN_SENSOR_MISSING` | Do not fly. The firmware is probably for another version of the board: flash firmware for the board name reported before (the message names it), then restore the settings backup |
| `TRANSFER_COMPLETE_RESET_UNCONFIRMED` | Unplug and reconnect, then `fpv-flasher verify` |
| `RESULT_UNCERTAIN` | `fpv-flasher verify`; if it is not what you flashed, flash again |
| `FLASH_FAILED` | Enter DFU by hand and flash again |

A successful flash does not mean flight-ready. Check sensors, receiver, modes, motor direction and failsafe before flying.

## After flashing: your settings

Settings usually survive, because the flash area they live in is left untouched. New firmware can still reset them if it considers them incompatible. Your backup is in `~/.local/share/fpv-flasher/backups/<date>_<board>/`:

- `fpv-flasher restore` puts the settings in `diff_all.txt` back. It saves the current settings first, shows what would change, asks, and reads the result back. Lines the new firmware does not accept are listed, and nothing is stored without asking you.
- By hand instead: paste `diff_all.txt` into the Betaflight CLI after reviewing it, then `save`.
- Do not paste a full `dump` across firmware versions.

Results of `restore` (exit code): settings equal to the backup, or already equal (0); stored but not all as in the backup, or stored but not read back (3); nothing changed (1).

## A flight controller that does not respond

`fpv-flasher rescue` tells you how to enter DFU mode by hand, waits for the flight controller to appear there, and flashes step by step. It offers the firmware file this computer last verified on that same flight controller (matched by the serial number it shows in DFU mode, and by the file's checksum); otherwise it asks for a file. `--file` names one directly.

## Other cases

| Situation | Command |
|---|---|
| The flight controller does not start, or is already in DFU mode | `fpv-flasher flash --file firmware.hex` (no backup is possible) |
| You want a clean start, settings included | add `--full-erase` |
| No udev rule installed | add `--sudo`, or see [installation.md](installation.md) |
| Several devices connected | add `--port-path` with the USB port `fpv-flasher detect` shows |
| A `.bin` file | flashed at the start of the device's flash unless you give `--address` |
| What was flashed before | `fpv-flasher history` |

Problems are listed by message code in [troubleshooting.md](troubleshooting.md).
