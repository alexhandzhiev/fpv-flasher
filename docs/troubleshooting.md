# Troubleshooting

Every message fpv-flasher shows has a code in the corner of its box. Find the code below.

Run with `--verbose` for technical detail on unexpected problems. The log file (path printed after a flash, in `~/.local/state/fpv-flasher/logs/`) holds every command and all `dfu-util` output.

## Entering DFU mode by hand

1. Unplug the USB cable.
2. Hold the BOOT button on the flight controller.
3. Plug the cable in while holding the button, then release it.

Some boards have two BOOT pads to bridge instead of a button; check the board's manual. In DFU mode `fpv-flasher detect` shows the device as `DFU`.

A flight controller cannot be bricked by a failed flash. The DFU bootloader is built into the chip, so you can always enter DFU and flash again.

## Finding a device

| Code | Meaning | What to do |
|---|---|---|
| `E_NO_DEVICE` | Nothing that looks like a flight controller is connected | Use a data cable (not charge-only), another port, no hub |
| `E_PORT_BUSY` | Another program has the serial port | Close Betaflight Configurator and serial monitors |
| `E_NO_ACCESS_SERIAL` | Your user may not open the serial port | `fpv-flasher permissions` |
| `E_NO_ACCESS_DFU` | Your user may not use the device in DFU mode | `fpv-flasher permissions` while in DFU mode, or flash with `--sudo` |
| `E_NO_MSP` | The device did not answer as a flight controller | Wait a few seconds; replug |
| `E_MULTIPLE` | Several candidates, none chosen | Unplug the others or use `--port-path` |
| `E_SERIAL_LOST` | The serial connection dropped | Check the cable, wait a few seconds, run again |
| `E_NO_USB_PATH` | The serial port's USB port is unknown | Connect directly by USB |
| `W_DFU_SERIAL_CHANGED` | The device in DFU mode is not the one seen at the last verified flash on that port | Make sure only the intended flight controller is connected |
| `W_MODEMMANAGER` | ModemManager may grab the serial port | Install the rule from `fpv-flasher permissions` |

## Setup

| Code | Meaning | What to do |
|---|---|---|
| `E_DFU_UTIL_MISSING`, `E_DFU_UTIL_BROKEN` | `dfu-util` is not installed, or does not run | `sudo apt install --reinstall dfu-util` |
| `W_DFU_UTIL_VERSION` | The installed `dfu-util` is not a version fpv-flasher was tested with (0.11) | You can continue; treat a failed or uncertain result as "possibly changed" and flash again |
| `E_CONFIG` | A value in `config.toml` is wrong | Fix or delete the line named in the message |
| `E_SUDO`, `E_SUDO_UNSAFE_TOOL` | sudo refused, or the `dfu-util` found is not a system-installed copy | Use the packaged `dfu-util`, or set up access with `fpv-flasher permissions` |
| `E_CHECK_CRASHED` | A check hit an unexpected problem | Run again; see the log |

## Firmware file

| Code | Meaning | What to do |
|---|---|---|
| `E_HEX_CORRUPT` | The HEX file is damaged or cut short | Download it again |
| `E_HEX_AS_BIN` | A `.bin` file contains HEX text | Rename it to `.hex` |
| `E_LAYOUT_UNUSUAL` | The chip's memory description is one fpv-flasher does not handle | Use the manufacturer's tool |
| `E_NO_FIT`, `E_NO_ALT` | The firmware does not fit this chip's flash | It is for a different board |
| `E_ADDRESS_AMBIGUOUS` | A `.bin` could not be placed | Use the `.hex`, or give `--address` |
| `E_TARGET_MISMATCH` | File is for another board, or another version of this board. Refused | Use the firmware for the board `detect` shows. `--other-board` allows it, only on the manufacturer's word |
| `W_TARGET_MISMATCH` | The same, allowed with `--other-board` | Type FLASH only if the manufacturer names that firmware |
| `W_TARGET_UNKNOWN` | The file does not name a board | Check where it came from |

## Flashing

| Code | Meaning | What to do |
|---|---|---|
| `E_PREFLIGHT`, `E_PREFLIGHT_DFU` | A check failed; nothing was written | Fix the listed check and run again |
| `E_NOT_IN_DFU` | The automatic restart into DFU did not work | Enter DFU by hand, run again |
| `E_FLASH_NOT_STARTED` | `dfu-util` stopped before erasing | Check the connection, run again |
| `E_FLASH_INTERRUPTED`, `E_STALL`, `E_CANCELLED_DURING` | The write stopped part-way | Enter DFU by hand, flash again |
| `E_ERASE_INTERRUPTED` | A `--full-erase` stopped after it began | Assume firmware and settings are gone; enter DFU, flash again |
| `E_STILL_RUNNING` | `dfu-util` (under `--sudo`) could not be stopped | Wait a minute before unplugging, then flash again |
| `E_WRITE_PHASE_CRASH` | fpv-flasher itself failed after writing began | `fpv-flasher verify`; if the FC does not start, enter DFU and flash again |
| `I_STOPPED_IN_DFU` | You stopped before the write, with the device in DFU mode | Replug to return to normal use |
| `I_STOPPED_EARLY` | You stopped before the write; the device is not in DFU mode | Nothing to do; replug if it does not start normally |
| `E_BACKUP_IN_DFU` | `backup` was run with the device in DFU mode | Replug without holding BOOT, run again |
| `E_READBACK_DIFF` | Data read back differs from the file | Do not fly; flash again, try another cable |

## After flashing

| Code | Meaning | What to do |
|---|---|---|
| `W_STAYS_DFU` | Written, but still in DFU mode | Replug without holding BOOT, then `fpv-flasher verify` |
| `W_NO_RECONNECT` | Written, but the flight controller did not come back | Replug, then `fpv-flasher verify`. If it never starts, the firmware may be for another board: enter DFU and flash the right one |
| `W_WAIT_STOPPED` | You skipped the wait for the restart | Replug if needed, then `fpv-flasher verify` |
| `W_UNCONFIRMED_NO_RESTART` | The write was not confirmed and the FC did not restart | Enter DFU, flash again |
| `W_TRANSFER_UNCONFIRMED` | The FC restarted, but `dfu-util` did not confirm the write in the usual way | Check carefully before flying; flash again with `--readback` to be sure |
| `I_ALREADY_INSTALLED` | Before the flash: the file is the build already installed. You are asked whether to flash it again | Answer no to leave it; yes to flash and have everything compared afterwards |
| `I_SAME_BUILD` | The firmware flashed is the build that was already installed; says whether sensors and settings are the same too | Nothing |
| `W_SETTINGS_CHANGED` | The settings read after the flash differ from the backup | Compare `after_flash_diff_all.txt` with `diff_all.txt` in the backup folder; `fpv-flasher restore` puts the backup's settings back |
| `E_RESTORE_OTHER_BOARD` | The backup chosen for `restore` was made from a different board | Choose a backup made from the connected board |
| `E_RESTORE_BACKUP_UNUSABLE` | The backup folder is not one of fpv-flasher's, or its settings file was changed or damaged | Choose another backup |
| `E_RESTORE_INTERRUPTED` | The connection was lost while settings were being sent; nothing was stored | Reconnect the flight controller and run `restore` again |
| `E_NO_BACKUP` | No backup on this computer was made from the connected board | Name a backup folder with `--backup` |
| `W_IDENTITY_UNVERIFIED` | Written and restarted, but it reports the same as before | Same version as before and the file cannot be shown to be the installed build; `--readback` gives certainty |
| `W_LAST_FLASH_UNFINISHED` | An earlier flash never recorded a result | If the FC misbehaves, enter DFU and flash again |
| `I_NO_LAST_FLASH`, `I_NO_RECORD_FOR_DEVICE` | `verify` has no earlier flash of this flight controller to compare with | Nothing to do; the identity shown is what it reports now |
| `W_VERSION_MISMATCH` | Reported version differs from the file name | `fpv-flasher verify`; flash again if it still differs |
| `W_BOARD_CHANGED` | The board name changed after the flash | You flashed a different target; check sensors and outputs |

### "Error during download get_status"

`dfu-util` prints this after a completed write when the flight controller restarts before answering the last status request. fpv-flasher does not treat it as a failure: it checks that erase and write completed, then waits for the flight controller and reads its version.

### Gyro missing or settings gone after a flash

Check the board target first (`fpv-flasher detect`), then the firmware you flashed. A different target can boot and still not find the sensors. Do not assume hardware damage. Your settings backup is under `~/.local/share/fpv-flasher/backups/`; put it back with `fpv-flasher restore`, or apply `diff_all.txt` by hand in the Betaflight CLI after reviewing it; do not paste a full `dump` across firmware versions.
