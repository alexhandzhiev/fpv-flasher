# fpv-flasher

A command-line tool for Linux that flashes Betaflight firmware to a flight controller over USB DFU. A wizard walks you through the whole flash step by step: it finds the flight controller, gets the firmware, checks everything before it writes anything, backs up the settings, flashes and verifies. It explains every problem in plain language and never reports more than it has proven.

It is not tied to a particular drone. USB IDs, flash addresses, flash size, interfaces and the board name are all read from the connected device or from the firmware file.

## Why this exists

It started with one drone on one Linux computer: Betaflight's own app would not flash it unless the flight controller was first restarted into DFU mode by hand. Getting there meant working out USB permissions, groups and `dfu-util` commands one at a time, with little to say what was wrong when a step failed.

fpv-flasher does that whole path itself. It sets up the computer's permissions, asks the flight controller to restart into DFU mode, checks the firmware file against the board, backs up the settings, writes the firmware, and confirms afterwards that the flight controller came back as expected.

## Install

fpv-flasher runs on Linux with Python 3.12 or newer. The code lives at [github.com/alexhandzhiev/fpv-flasher](https://github.com/alexhandzhiev/fpv-flasher); you do not need to clone it to use the tool. Pick one of the two ways below; both give you the same `fpv-flasher` command.

### Ubuntu 26.04 and other recent Debian-based systems: the .deb

Download [fpv-flasher_0.1.0_all.deb](https://github.com/alexhandzhiev/fpv-flasher/releases/download/v0.1.0/fpv-flasher_0.1.0_all.deb) and install it, or do both from a terminal:

```bash
wget https://github.com/alexhandzhiev/fpv-flasher/releases/download/v0.1.0/fpv-flasher_0.1.0_all.deb
sudo apt install ./fpv-flasher_0.1.0_all.deb
```

This also installs `dfu-util` and everything else the tool needs. Newer versions appear on the [releases page](https://github.com/alexhandzhiev/fpv-flasher/releases).

If `apt` says it cannot satisfy a dependency, your system's Python libraries are too old for the .deb (it needs `python3-typer` 0.12 or newer). Use the other way instead.

### Any other Linux: pipx

```bash
sudo apt install dfu-util pipx git      # or the same packages with your distribution's package tool
pipx ensurepath                         # once; then open a new terminal
pipx install git+https://github.com/alexhandzhiev/fpv-flasher
```

`pipx` fetches the code from GitHub itself and puts the `fpv-flasher` command on your path.

### After installing

Then set the computer up, with the flight controller plugged in:

```bash
fpv-flasher setup
```

It looks at this computer, lists what is missing, and after one "y" (and your password, once) does all of it: installs `dfu-util` with the package tool your distribution has, adds you to the group its serial ports belong to, and adds access rules for the flight controller in normal and in DFU mode. The first `flash`, `wizard` or `manual` offers the same thing by itself if something is missing. `fpv-flasher diagnose` shows the result.

Updating: install the newer .deb, or run `pipx install --force git+https://github.com/alexhandzhiev/fpv-flasher`. Details, development setup and uninstalling: [docs/installation.md](docs/installation.md).

## Use

Plug the flight controller in, close Betaflight Configurator (only one program can use the flight controller), and start it:

```bash
fpv-flasher
```

A menu opens. From there you answer on screen; there are no commands to remember:

```
1  Flash, step by step
2  Flash, picking the steps yourself
3  Flash a firmware file I already have
4  My drone does not respond
5  Put my settings back from a backup
6  Set this computer up
7  Show what is connected
8  Show all commands
```

### Step by step: the wizard

Choice 1, or `fpv-flasher wizard` directly. The wizard shows the eight steps of a flash, asks y/n before each one, does it, ticks it off and moves to the next. It finds the flight controller and downloads the newest stable firmware for its board by itself. If a check fails, nothing is written.

| # | Step | What it does to the flight controller |
|---|---|---|
| 1 | Find the flight controller | reads only |
| 2 | Get the firmware (a release downloaded for the board, or your own file) | reads only |
| 3 | Check the computer, the flight controller and the firmware | reads only |
| 4 | Back up the settings | reads; it restarts if you stop here |
| 5 | Restart into DFU mode | restarts it into DFU mode |
| 6 | Check the flight controller in DFU mode, show the plan | reads only |
| 7 | Write the firmware | erases and writes; you type `FLASH` to confirm |
| 8 | Check the result: restart, firmware, sensors, settings | runs by itself right after step 7 |

A finished step gets a green ✔, a failed one a red ✘ (it can be tried again), and a result that could not be fully verified a yellow `!`. Answering `n` or `q` stops, and you are told what state the flight controller is in.

### Picking the steps yourself: manual

Choice 2, or `fpv-flasher manual` directly. The same list, but you choose which step to do by typing its number, then y/n. A step that rests on an earlier one says which to do first: the firmware cannot be written before the checks, the backup and the DFU checks are done. Steps 1 to 3 can be repeated until the flight controller is in DFU mode; doing one again unticks the steps after it.

To use a firmware file you already have, take choice 3 and type its path, or start `wizard` or `manual` with `--file firmware.hex`. Both take the options listed under [Options](#options).

### Without questions per step: flash

```bash
fpv-flasher flash --release latest          # download for this board, then run all eight steps
fpv-flasher flash --file firmware.hex       # the same with your own file
fpv-flasher flash --file firmware.hex --dry-run   # run the checks only; touches nothing
```

`flash` runs the same eight steps in one go. It still asks before the restart into DFU mode and before the write.

### Putting your settings back

Choice 5, or `fpv-flasher restore` directly. A newer firmware version can reset settings; this puts back the ones from a backup, which is taken before every flash.

1. It offers the backups made from the board that is connected, newest first. A backup from another board is refused.
2. It reads the settings as they are now and saves them as a new backup first, so there is always a way back.
3. It shows what would change and asks. If nothing differs, nothing is sent.
4. It sends the backup's lines one by one. Lines the firmware does not accept (a setting that was renamed or removed between versions) are listed, and you are asked whether to store the rest. Saying no stores nothing.
5. It stores the settings, waits for the restart, reads them back and says whether they now equal the backup.

Settings are only stored by the last command. If you say no, or the cable comes out on the way, the flight controller restarts with the settings it had.

### A drone that does not respond

Choice 4, or `fpv-flasher rescue` directly. For a flight controller that no longer answers (a wrong or interrupted flash). It tells you how to enter DFU mode by hand (hold BOOT while plugging in), waits until the flight controller shows up there, and then flashes step by step.

If this computer flashed that same flight controller before and verified the result, it offers that firmware file again. Otherwise it asks for a file: in DFU mode a flight controller cannot say which board it is, so the choice of firmware is yours. No settings backup is possible in DFU mode, and you type `FLASH WITHOUT BACKUP` to confirm.

### Other commands

None of these are needed for a flash; the wizard does all of it. They look at things, or do one part on its own:

```bash
fpv-flasher detect                      # what is connected, and what it reports
fpv-flasher detect --passive            # what is plugged in, without opening any device
fpv-flasher watch                       # show devices as they come and go (Ctrl-C ends it)
fpv-flasher firmware list               # releases that exist for the connected board
fpv-flasher firmware download           # get the latest stable one (or --release 2026.6.2)
fpv-flasher verify                      # what the flight controller reports now
fpv-flasher history                     # earlier flashes done from this computer
fpv-flasher backup                      # save settings (restarts the flight controller)
fpv-flasher restore                     # put a backup's settings back (asks first)
fpv-flasher rescue                      # flash a flight controller that only shows up in DFU mode
fpv-flasher permissions                 # check USB/serial access and show the fix
fpv-flasher diagnose                    # system report
```

### Where the firmware comes from

`firmware list`, `firmware download` and `flash --release` use Betaflight's public build service (build.betaflight.com), which makes each file to order from a list of features such as the receiver protocol and the video system. fpv-flasher asks the flight controller which board it is and which features it was built with, and requests the same features in the release you choose, so the receiver and OSD keep working. The download is compared with the checksum the service publishes and saved in `~/.local/share/fpv-flasher/firmware/`.

If the flight controller does not report its features (older firmware, or a build made elsewhere), the service's standard set is used and you are warned; name them yourself with `--option USE_...` (repeatable). `--board NAME` asks for a board without a flight controller connected. Unstable releases are only used when you name them; `latest` is the newest stable release that was not withdrawn. These commands need an internet connection and send the board name, release and feature list to the service. Flashing a file you already have needs no connection.

### Is it the right firmware for this drone?

Betaflight knows boards, not drones, and publishes no "recommended firmware" for a model; only the drone's manufacturer does, on its support pages. fpv-flasher therefore checks what can be read, and warns without blocking:

| Check | What it catches |
|---|---|
| Board name in the file equals the name the flight controller reports | Firmware for a different board |
| Manufacturer and processor the build service lists equal what the flight controller reports | A different board that shares the name |
| Other versions of the board exist (`X`, `X_V2`, `X_V3`) | Shown, so you know a hardware revision can need its own firmware |
| Same features as the installed firmware, and each still offered in the chosen release | A receiver or video system that would stop working |
| Version direction | A downgrade, a step to a newer series (settings may be reset), a development version |
| Gyro and other sensors detected before the flash, compared after it | Firmware that runs but does not see the board's sensors: outcome `WRITTEN_SENSOR_MISSING`, with the board and version to go back to |

Firmware for a board other than the one the flight controller reports is **refused**: versions of one board (`_V2`, `_V3`) carry different chips, and the wrong one runs but cannot find the gyro. Only if the manufacturer names a different firmware for your hardware revision, use `--board` or `--file` together with `--other-board`.

### What `flash` does, in detail

1. **Checks before DFU:** tool present, disk space, one flight controller selected, identity read, firmware file valid, firmware matches the board. If all pass, it saves a settings backup and re-reads it from disk.
2. Asks, then restarts the flight controller into DFU mode itself (Betaflight only; otherwise it tells you to do it by hand).
3. **Checks in DFU:** device reachable, memory layout read, every block of the firmware fits in writable flash, files unchanged.
4. Shows the plan: what is written where, the exact ranges erased, and the exact `dfu-util` command(s). You type `FLASH` to continue (`FLASH WITHOUT BACKUP` if you started in DFU mode, where no identity check or backup is possible).
5. Writes (the first block of the firmware last, so it carries the restart request), waits for the flight controller to restart, and reads its version back.
6. Reads the settings again and compares them with the backup (this restarts the flight controller once more). What it read is kept next to the backup as `after_flash_diff_all.txt`. Changed settings are reported with the lines that differ; they do not change the outcome, because a newer version legitimately resets or renames settings.
7. Reports transfer, restart, firmware identity, sensors and configuration separately, then prints a pre-flight checklist.

If any check fails, nothing is written. A failed check cannot be overridden.

Ctrl-C during a write does not stop it: the first press warns, a second within 5 seconds stops the transfer and leaves incomplete firmware (recoverable through DFU). While waiting for the restart, Ctrl-C just skips the wait.

### Results

| Result | Meaning | Exit code |
|---|---|---|
| `FLASH_SUCCESS` | Written, restarted, and there is evidence the new firmware is running | 0 |
| `WRITTEN_IDENTITY_UNVERIFIED` | Written and restarted, but nothing proves it runs the file's firmware (the same version flashed again from a file that cannot be shown to be the installed build). Use `--readback` to be certain. When the file is the build already installed, the checks say so and you are asked whether to flash it again. Flashing the installed build again is `FLASH_SUCCESS`, with a note that it is the same build and whether the sensors and settings are the same too, when the file carries the build key the flight controller reports and everything it reports is unchanged | 3 |
| `TRANSFER_COMPLETE_RESET_UNCONFIRMED` | Written; the restart was not seen | 3 |
| `RESULT_UNCERTAIN` | The write or the running version could not be confirmed | 1 |
| `FLASH_FAILED` | The write did not complete, or was stopped part-way | 1 |
| `WRITTEN_SENSOR_MISSING` | Written and running, but a sensor the old firmware detected is gone: probably firmware for another version of the board | 3 |
| `CANCELLED` | Stopped before anything was changed | 1 |

### Options

| Option | Effect |
|---|---|
| `--file` / `--release` | Exactly one: a firmware file you have, or a release to download for the connected board (`latest` or a version). |
| `--other-board` | Allow firmware for a board other than the one the flight controller reports. Without it such a flash is refused. |
| `--option`, `--board` | With `--release`: features to build in, and the board name when no flight controller can be asked. |
| `--dry-run` | Run the checks and stop. No backup (that would restart the flight controller), no DFU restart, no write. |
| `--full-erase` | Erase the whole chip, including settings. |
| `--sudo` | Run `dfu-util`, and only `dfu-util`, with sudo. |
| `--readback` | Experimental: read the firmware back and compare before restarting. |
| `--address` | Where to write a `.bin` file. Normally taken from the device. Not allowed with `.hex`. |
| `--port-path` | Choose a device by USB port when several are connected. |
| `--dump` | Include the full `dump` in the backup. |

### Settings are kept by default

A HEX file can define separate blocks with untouched flash between them, and Betaflight keeps stored settings in such an area. fpv-flasher writes each block on its own and leaves the rest alone. The device erases whole pages, so the unused remainder of a block's first and last page is erased too; the flash plan lists the exact ranges. Converting the HEX with `objcopy` and flashing the result overwrites that area and wipes the settings.

The new firmware may still reset settings it considers incompatible. Keep the backup either way.

## What has been tested

| Feature | Status |
|---|---|
| USB/DFU/serial detection | Tested with hardware (normal mode, and DFU mode during the one real flash) |
| MSP identification, year-based versions | Tested with hardware (BETAFPVG473_V3, Betaflight 2026.6.2) |
| HEX parsing and block planning | Tested against a real firmware file and its known-good binary |
| Target matching | Tested against a real firmware file |
| Preflight gate, dry run | Tested with hardware (dry run); every failure path tested without hardware |
| Settings backup through the CLI | Tested with hardware (BETAFPVG473) |
| Automatic restart into DFU (`bl`) | Tested with hardware once (BETAFPVG473, the installed Betaflight 2026.6.2 build flashed again); other cases tested without hardware |
| Writing with `dfu-util`, progress, result classification | Tested with hardware once (BETAFPVG473, the installed Betaflight 2026.6.2 build flashed again); other cases tested without hardware |
| Writing a HEX as separate blocks (two `dfu-util` runs) | Tested with hardware once (BETAFPVG473, the installed Betaflight 2026.6.2 build flashed again); other cases tested without hardware |
| Ctrl-C guard, stall detection | Tested without hardware |
| Stopping a transfer under `--sudo` | Tested without sudo (simulated refusal); not tested with real sudo |
| Backup completeness check (marker echo) | Tested without hardware; relies on the Betaflight command line echoing a comment line |
| Restart detection and version check after flashing | Tested with hardware once (BETAFPVG473, the installed Betaflight 2026.6.2 build flashed again); other cases tested without hardware |
| Sensors and settings compared after flashing | Tested with hardware once (same build: both unchanged); a difference has only been seen in simulation |
| Firmware list and download from the build service | Tested against the real service for BETAFPVG473 |
| `wizard`, `manual`, `setup` | Read-only steps tested with hardware; the rest, and applying `setup` with real sudo, tested without hardware |
| `restore` (putting settings back), `rescue` (flashing from DFU mode with the last verified firmware) | Tested without hardware only. How a real flight controller answers a refused line has not been seen |
| `--readback`, `--full-erase` | Experimental, tested without hardware |
| `permissions --install` | Tested without sudo (the commands it runs are checked, not executed) |
| `--sudo` flash | Tested end to end with a stand-in sudo; not tested with real sudo |
| Flash history, noticing a different device on the same port | Tested without hardware |
| `--json` mode, `detect --passive`, `watch`, background sessions (`fpv_flasher.api`) | Tested without hardware |

"Without hardware" means against a simulated flight controller and a stand-in `dfu-util` (see `tests/`). The `dfu-util` output those tests use follows version 0.11's source code, not a capture from a device. `tools/capture_fixtures.sh` captures real output (read-only) once a flight controller is in DFU mode.

### Before the first real flash

- Run `fpv-flasher flash --file … --dry-run` and read the report.
- Keep the firmware file you know works, and know how to enter DFU by hand (BOOT button). A failed or interrupted flash cannot brick the board: the DFU bootloader is in ROM, so you can always flash again.
- Expect that the first run on hardware may expose differences from the simulation. The log (path printed at the end, under `~/.local/state/fpv-flasher/logs/`) records every command and all `dfu-util` output.

## Configuration

Optional file: `~/.config/fpv-flasher/config.toml` (see `config.example.toml`). It holds timeouts and the path to `dfu-util`. There are no device settings to configure.

Board profiles are optional notes for a board; see [docs/profiles.md](docs/profiles.md).

## Files

| What | Where |
|---|---|
| Backups | `~/.local/share/fpv-flasher/backups/` |
| Downloaded firmware | `~/.local/share/fpv-flasher/firmware/` |
| Prepared binary blocks | `~/.cache/fpv-flasher/images/` |
| Logs, lock, flash history, known devices | `~/.local/state/fpv-flasher/` |

## More

- [docs/installation.md](docs/installation.md)
- [docs/flashing.md](docs/flashing.md): step by step. It replaces the PDF how-to in this folder, which recommends two methods that do not work or that wipe settings.
- [docs/troubleshooting.md](docs/troubleshooting.md)
- [docs/frontend.md](docs/frontend.md): building a graphical interface on top, from Python or through `fpv-flasher --json`
- [fpv-flasher_claude_project_spec.md](fpv-flasher_claude_project_spec.md): the full specification
