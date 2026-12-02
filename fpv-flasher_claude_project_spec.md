# Project Specification: Linux Betaflight Firmware Flashing CLI

**Project:** `fpv-flasher`  
**Platform:** Linux (developed and tested on Ubuntu 26.04)  
**Scope:** any flight controller that exposes a USB DFU bootloader  
**Test hardware:** BETAFPV Meteor75 Pro II and Pavo 20 Pro II (see "Test hardware and field notes")

## Goal
Build a safe, polished CLI that detects a flight controller (FC), backs up its configuration, validates a firmware file, flashes it via DFU, and verifies the result. The tool is generic: it must work with any DFU-capable FC without code changes.

## Design principles
1. **Detect, never hard-code.** No device-specific value lives in code: no VID/PID, flash address, flash size, alternate interface, serial number, board target, MCU name, or device path. Every such value comes from the device, the firmware file, or the user, and the flash plan shows where each value came from.
2. **The FC is the source of truth for its identity.** The board target is what the FC reports, never what the drone is called.
3. **Every failure is explained.** Each step has user-facing messages that say what happened, the likely cause, and what to do next (see "User-facing messages").
4. **Never claim more than was proven.** Transfer, reset, firmware identity, and configuration are reported separately. The tool never says "flight ready".
5. **A bad flash is recoverable.** The DFU bootloader lives in ROM, so an interrupted or wrong flash cannot permanently brick the FC. The real risks are a wrong target and a lost configuration; safety effort goes there.

## Where each value comes from

| Value | Source |
|---|---|
| DFU device | USB enumeration of devices exposing the DFU interface class in DFU mode; not filtered by VID/PID |
| VID/PID, serial, USB port path | USB descriptors / sysfs of the detected device |
| Alternate interface | The alt setting whose memory layout contains the firmware's address range |
| Flash start, size, page layout, writable regions | The DfuSe memory layout string reported by the device |
| Flash address | HEX: the addresses in the file. BIN: start of the device's internal flash region, shown in the plan, overridable with `--address` |
| Board target, manufacturer, firmware variant and version, API version | MSP queries in normal mode |
| Serial port | Enumerated USB serial ports, confirmed by an MSP reply; no fixed `/dev` name patterns |
| External tool paths (`dfu-util`) | Looked up on `PATH`, overridable in config |
| Timeouts | Config with documented defaults |
| Cache, backup, log directories | XDG directories via `platformdirs` |

If a value cannot be detected, the tool says which one, why, and how the user can supply it. It never substitutes a guess.

## Core workflow
1. **Detect** connected FCs and their mode: normal (serial/MSP) or DFU.
2. **Identify (normal mode)** over MSP: board target, manufacturer, firmware variant and version, API version. Record the USB port path.
3. **Back up** the configuration through the Betaflight CLI.
4. **Select firmware** (local file in the MVP).
5. **Validate** the file and, for HEX, parse it into a binary image with its real addresses.
6. **Enter DFU**: the tool sends the reboot-to-bootloader command itself and waits for a DFU device to appear on the same USB port path.
7. **Inspect the DFU device**: read its memory layout, pick the alternate interface, check the image fits in writable flash.
8. **Pass the preflight gate, show the flash plan** with the gate report, and require explicit confirmation.
9. **Flash** with `dfu-util`, selecting the device explicitly.
10. **Read back and compare** the written image when the device allows it.
11. **Leave DFU**, detect reconnect, and verify firmware version and target over MSP.
12. **Present the post-flash checklist.**

**Starting in DFU mode.** If the FC is already in DFU (BOOT button, or no working firmware), steps 2–3 are impossible: a DFU bootloader reports only USB IDs, a serial, and a memory layout. It cannot report the board target or the installed firmware. The tool explains this, states that no backup can be taken and the target cannot be confirmed, and requires a typed acknowledgement before continuing: the phrase to type is `FLASH WITHOUT BACKUP` instead of `FLASH`, so the missing safeguards are named in what the user types.

## Preflight gate
Nothing is erased or written until every check below has passed. The checks run as one gate with one report, not as scattered tests along the way, so a problem is found before the device is touched rather than halfway through.

Each check ends as `PASS`, `WARN`, or `FAIL`:
- Any `FAIL` blocks the flash. There is no flag to override a `FAIL`.
- A `WARN` is listed in the flash plan and needs typed `FLASH` to continue.
- The report shows every check with its result, so the user sees what was verified, not just that something failed.

**Stage A: before the FC is rebooted into DFU**

| Check | Result if not met |
|---|---|
| `dfu-util` found and runs | FAIL |
| Log, cache, and backup directories writable, with enough free space | FAIL |
| No other `fpv-flasher` flash in progress (lock file) | FAIL |
| Exactly one FC selected | FAIL |
| Serial port opens and is not held by another program | FAIL |
| FC identity read over MSP (target, variant, version) | FAIL |
| Firmware file readable and valid; hashes recorded | FAIL |
| Target match | `MISMATCH_LIKELY` or `UNKNOWN`: WARN |
| Administrator access obtained, when `--sudo` is chosen | FAIL |
| Backup written, then re-read from disk and confirmed complete | FAIL |

The backup is the last Stage A check and runs only if every other one passed, because taking it puts the FC into its command line, which restarts it on exit. Access to the DFU device cannot be predicted in normal mode (the bootloader's USB identity is unknown until it appears), so it is checked in Stage B, where a failure still happens before anything is written.

**Stage B: in DFU, before the first write**

| Check | Result if not met |
|---|---|
| Exactly one DFU device, on the expected USB port path | FAIL |
| DFU device can be opened by this user (or via `--sudo`) | FAIL |
| Memory layout read and parsed | FAIL |
| An alternate interface covers the firmware's address range | FAIL |
| Every block fits entirely in writable flash | FAIL |
| Firmware file still matches the hash recorded in Stage A | FAIL |
| Binary block(s) stored in the cache and re-read correctly | FAIL |

The stored blocks are hashed once more after the user confirms, immediately before the first write. The device's DFU state is not a separate check: `dfu-util` reads and clears it when a transfer starts, before any erase.

Rules:
- If Stage A fails, the FC is never rebooted into DFU.
- If Stage B fails, nothing has been written. Say so explicitly: "Nothing was changed on your flight controller. Unplug and reconnect it to return to normal use."
- When the FC starts in DFU mode, the Stage A checks that need normal mode (identity, backup, target match) cannot run. They are shown as `NOT POSSIBLE` and the flash needs the typed acknowledgement described above.
- The gate hands over a fixed **flash plan** (device, blocks, exact commands, start address, erase ranges). It can only be built when both stages ran and every check ended PASS, WARN or NOT POSSIBLE; the code that writes accepts nothing else. "No check failed" is not the test: a check that did not run has not passed.
- The plan shows the exact page ranges that will be erased. `dfu-util` erases whole pages, so the part of a block's first and last page that the file does not define is erased and left blank; the plan says how much. Devices whose pages are not aligned power-of-two sizes are refused.
- After the typed confirmation and before the first write, re-check: prepared files unchanged, sudo still valid, and the same device (USB IDs and serial) still on that USB port.
- A device that has just entered DFU mode is given a few seconds to settle before a failed access check counts (access rules are applied a moment after it appears).
- Stage A also refuses: a `dfu-util` that is found but does not run, a config file with a wrong value, a serial port whose USB port is unknown, and with `--sudo` a `dfu-util` that other users could replace.
- `flash --dry-run` runs Stage A without the backup (a backup restarts the FC) and prints the report. It runs Stage B only if the FC is already in DFU; it never reboots the FC.
- Limit of the gate: flashing itself cannot be made all-or-nothing. Once writing starts, an interruption leaves incomplete firmware. That state is recoverable through DFU, and the gate exists to make it unlikely.

## Detection
- **DFU devices:** enumerate USB devices exposing a DFU interface in DFU mode. Collect VID/PID, serial, port path, every alternate interface, and each memory layout string. Peripherals such as cameras may also expose DFU; if more than one candidate exists, list them and ask the user to choose. Never auto-select.
- **Serial devices:** enumerate USB serial ports with their USB metadata and probe each with MSP. A port that answers MSP is an FC; one that does not is listed as "serial device, not responding as a flight controller".
- **Mode correlation:** a device re-enumerates on the same USB port when it switches between normal and DFU mode. Match on port path. Do not assume the serial string is the same in both modes.
- **Permission problems are a distinct result**, not "no device": a device that is present but cannot be opened is reported as such, with the fix.
- **States:** a device is in `NORMAL` or `DFU` mode. Everything else is reported as an explained message, not a state: nothing connected (`E_NO_DEVICE`), several candidates (`E_MULTIPLE`), no access (`E_NO_ACCESS_SERIAL`, `E_NO_ACCESS_DFU`), a port that does not answer as a flight controller (`E_NO_MSP`).
- **Unsupported bootloaders:** a DFU device that reports no DfuSe memory layout cannot be validated against; report it as unsupported rather than flashing blind.

## Identification
In normal mode use MSP for API version, firmware variant, firmware version, board info, and build info. Version parsing must handle both `4.x.y` and year-based (`2025.12.x`) schemes. Other MSP-speaking firmware (for example INAV) is identified by its variant and reported as such; Betaflight is the tested path.

## Board profiles (optional data, not logic)
Profiles are data files (TOML) keyed by the **board identifier the FC reports**. A profile may carry only:
- how to enter DFU on that board (BOOT button or pad location);
- field notes and warnings (for example a known-problem target);
- a human-friendly name.

Rules:
- The tool works fully with no profile; a missing profile is never an error.
- A profile never supplies an address, size, VID/PID, interface, or serial.
- A profile may raise warnings but never selects a target or overrides what the FC reports.
- Users can add profiles in their config directory.

## Firmware
### Sources
- **MVP: local file only** (`--file`).
- **Later phase: Betaflight cloud build.** Current Betaflight firmware is built on demand per target with selected build options (radio protocol, OSD, video system, and so on). A build with the wrong options flashes correctly but leaves the drone unusable, so this phase must let the user review the options and, where the FC reports its current build options, offer those as the default. Confirm the service API and what the FC reports before designing this phase.
- Use only official Betaflight or manufacturer sources; sources are configurable.
- Verify SHA-256 only when an authoritative checksum exists. Never claim checksum verification without one.
- Downloads go to the cache directory via a temporary file and atomic rename.

### Validation and conversion
- Support `.hex` and `.bin`.
- **HEX is always parsed in Python and converted to a binary image. A `.hex` file is never passed to `dfu-util`**: `dfu-util` does not understand Intel HEX and would write the file's text into flash as raw bytes.
- HEX: validate record structure and checksums, extract address ranges. Refuse data defined twice or addresses outside the device's writable flash, and say which addresses.
- **Write only what the file defines.** A HEX file can contain separate blocks with undefined flash between them (the Betaflight file tested has 480 bytes at the start of flash, then the main firmware 24 KiB later). Each block is written on its own, and the flash in between is neither erased nor written. That undefined area is where stored settings can live, so filling it (as `objcopy` does, with zeros) wipes them.
- Two blocks that share an erase page are written together, because erasing the page for one would destroy the other; the gap inside that page is filled with blank-flash values. Page sizes come from the device's memory layout, so this is decided in Stage B.
- BIN: non-empty; fits in the device's writable flash from the chosen address.
- No `objcopy` / `binutils` dependency.
- Preserve the original file; write the binary block(s) to the cache; record SHA-256 of the file and of each block.

### Target matching
Compare the FC-reported board target with evidence from the firmware (file name, strings inside the image, cloud-build metadata). Report one of `MATCH_LIKELY`, `MISMATCH_LIKELY`, `UNKNOWN` together with the evidence. A file name is a hint, not proof.
- `MISMATCH_LIKELY`: explain the mismatch and require typed `FLASH`.
- `UNKNOWN`: say the target could not be confirmed and require typed `FLASH`.

## Backup and restore
- Backup needs normal mode. Query MSP first, then enter the CLI and save `version`, `diff all`, and optionally `dump`.
- **A prompt followed by silence does not prove a command's output has ended** (lines of `diff all` also start with `# `). After each command a marker comment line is sent; the CLI only echoes typed text once it has finished printing, so everything received before the echo belongs to the command, and a missing echo fails the backup. To be confirmed on hardware.
- A backup is built in a hidden folder and published by rename, so a half-written one never looks like a backup.
- Leaving the Betaflight CLI reboots the FC. To avoid an extra reboot, enter DFU from the CLI session (`bl`) once the backup is saved.
- Store under the data directory in timestamped folders with metadata: board target, firmware version, serial, port path, tool version, OS. Never overwrite an existing backup.
- Restore is not in the MVP. When added, it replays `diff all` (never a blind full `dump` across versions), shows the commands for review, and requires approval.

## Flash engine
- Run `dfu-util` through subprocess argument arrays. Never `shell=True`.
- Select the device explicitly by serial and port path; pass the detected alternate interface and the address taken from the file. One run per block. `dfu-util` tells the bootloader to start the firmware at the address of the run that carries `:leave`, so that run must be the block at the lowest address (the start of the firmware, where its vector table is). That block is therefore written last, which also means a half-written firmware cannot start. Command shape (every value is detected or derived):
  ```text
  dfu-util -p <PORT_PATH> -S <SERIAL> -a <ALT> -s <ADDRESS>[:leave] -D <BLOCK.bin>
  ```
- Show the exact command, device, target, file, hashes, address, size, erase policy, and warnings before asking for confirmation. Use typed `FLASH` for uncertain or destructive cases.
- **Erase policy:** by default only the pages of the blocks being written are erased, so flash the file does not define, including stored settings, is left alone (the new firmware may still reset settings it considers incompatible). `--full-erase` wipes the whole chip including settings. The plan states the policy and what is left untouched.
- **Progress:** report real erase/download progress parsed from `dfu-util` output. Confirm on hardware that progress streams when output is piped; use a pseudo-terminal if it does not.
- **Timeouts** per stage, configurable.
- **Cancellation:** during erase/write, Ctrl-C does not stop immediately: the first press warns, and a second press within a few seconds stops the transfer. While waiting for the FC to restart, Ctrl-C skips the wait and keeps the result. If the flash is interrupted, state plainly that the FC now has incomplete firmware, that it is not bricked, and how to re-enter DFU and retry.
- **sudo:** if access is denied and the user chooses the sudo fallback, elevate only the `dfu-util` subprocess. The tool itself never runs as root.

## Verification and result classification
1. **Read-back (`--readback`, opt-in while experimental):** flash without leaving DFU, read the written range back with `dfu-util -U`, compare its hash with the image, then send the leave request. If read-back is refused (for example read protection), say so and continue with reduced confidence. The exact command sequence is to be confirmed on hardware; until then this is marked experimental.
2. **Leave/reset:** this known output after a completed transfer is a reset timing effect, not a failed flash:
   ```text
   Submitting leave request...
   dfu-util: Error during download get_status
   ```
   If erase and download completed, classify as `TRANSFER_COMPLETE_RESET_UNCONFIRMED` and proceed to reconnect.
3. **Reconnect:** wait for the device to reappear in normal mode on the same port path; query MSP for version, target, and build info and compare with expectations.

Outcomes: `FLASH_SUCCESS`, `WRITTEN_IDENTITY_UNVERIFIED`, `WRITTEN_SENSOR_MISSING`, `TRANSFER_COMPLETE_RESET_UNCONFIRMED`, `FLASH_FAILED`, `RESULT_UNCERTAIN`, `CANCELLED`. The final report lists transfer, read-back, reset/reconnect, firmware identity, and configuration review as separate lines. Never report success from the process exit code alone.

Rules for what may be claimed:
- **A transfer is confirmed** only when `dfu-util` says so in words and exits either with status 0 or with the known status error after a restart request. Exit status 0 without the text, or the text with any other exit, is `RESULT_UNCERTAIN`.
- **"Nothing was changed"** is said only when no run got as far as announcing an erase or a download. A full-chip erase counts as a change from the moment `dfu-util` announces it.
- **`FLASH_SUCCESS` needs evidence that the running firmware is the new one:** a matching read-back; or the reported version/revision changed and the reported revision occurs in the firmware file (or, failing that, the version changed to the one in the file name). Stage A recognises the installed build (check "Already installed", `I_ALREADY_INSTALLED`) and the question before DFU becomes `reflash_same_build`. Re-flashing the installed build is also `FLASH_SUCCESS` (with `I_SAME_BUILD`, which states that it is the same build and whether sensors and settings are too) when the FC reports the same build key, board, build date and features before and after and that build key occurs in the file. Otherwise, if what the FC reports is the same as before the flash, or the file says nothing about itself, the outcome is `WRITTEN_IDENTITY_UNVERIFIED`.
- **Settings are compared after the flash** (`aftercheck.py`): the family's settings command is run again and its non-comment lines compared with the backup. The `configuration` fact is `unchanged`, `changed` (`W_SETTINGS_CHANGED`, outcome unaffected) or `not_checked` (no backup, or the command line did not answer). The text read is saved in the backup folder as `after_flash_<file>`.
- **Firmware for another board is refused** (`E_TARGET_MISMATCH`) when the file names a board other than the one the FC reports, including another version of it; `--other-board` turns that into a warning.
- **Stopping a write is a failed flash**, not a cancellation, once anything was changed.
- **Every way out of the write phase is recorded.** Ctrl-C is held back from the first write until the result is known (one guard for the whole phase, not one per `dfu-util` run), and an unexpected problem in the tool ends in an explained `RESULT_UNCERTAIN` with what was known so far. A problem in the tool never stops a running `dfu-util`.

### Post-flash checklist
Firmware version and target; gyro/accelerometer; Setup model and board alignment; receiver and channels; UART/Ports; ARM and modes; failsafe; motor protocol, order, direction (props off); OSD; VTX/video; GPS; unexpected errors.

## User-facing messages
Every error and warning shown to the user has three parts: **what happened**, **the likely cause**, **what to do next**. Rules:
- Plain language; no tracebacks, exit codes, or raw tool output on screen. Raw output goes to the log; `--verbose` adds technical detail for unexpected problems.
- Messages use detected facts (device name, port, file name, addresses), not generic text.
- Each message has a stable code so docs and troubleshooting can reference it.
- Messages live in one catalog module, not scattered through the code, and each one is covered by a test.
- If a board profile has DFU-entry instructions, include them; otherwise give the generic instructions.

Required coverage (wording is illustrative):

| Step | Condition | Example message |
|---|---|---|
| Setup | `dfu-util` missing | "The flashing tool `dfu-util` is not installed. Install it with your package manager (on Ubuntu: `sudo apt install dfu-util`), then run this again." |
| Detect | Nothing connected | "No flight controller found. Check that the USB cable carries data (not charge-only), try another port, and connect directly rather than through a hub." |
| Detect | Present but not accessible | "A flight controller is connected but this user is not allowed to access it. Run `fpv-flasher permissions` to see the fix, or retry with `--sudo`." |
| Detect | Serial port busy | "The port is in use by another program. Close Betaflight Configurator or any serial monitor and try again." |
| Detect | Several candidates | "Found 3 devices in DFU mode. Unplug the ones you are not flashing, or pick one from the list." |
| Identify | No MSP reply | "The device on <port> did not answer as a flight controller. It may still be starting up, or it may not be running Betaflight." |
| Backup | In DFU, no backup possible | "The flight controller is in DFU mode, so its settings cannot be saved first. If you need a backup, unplug it, reconnect normally, and run this again." |
| Firmware | Corrupt HEX | "<file> is damaged: line 214 fails its checksum. Download the firmware again." |
| Firmware | Does not fit | "This firmware needs <n> KiB but the flight controller has <m> KiB of flash. It is probably built for a different board." |
| Firmware | Target mismatch | "The flight controller reports board <A>, but this firmware looks like it is for <B>. Flashing the wrong target can leave sensors or outputs not working." |
| Preflight | A check failed | "Not ready to flash: 1 of 17 checks failed. Backup could not be saved because the disk is full. Nothing was changed on your flight controller." |
| Enter DFU | Did not enter DFU | "You're not in DFU mode. The automatic reboot did not work; check the DFU mode instructions for your drone or flight controller (usually: unplug, hold BOOT, plug in, release)." |
| Flash | Device vanished mid-flash | "The connection dropped while writing. The flight controller now has incomplete firmware but is not damaged. Put it in DFU mode and run the flash again." |
| Flash | Stage timeout | "Erasing took longer than <t> seconds with no progress. Check the cable, then put the flight controller in DFU mode and retry." |
| Verify | Read-back differs | "The data read back from the flight controller does not match the firmware file. Do not fly. Flash again; if it repeats, try another cable or port." |
| Verify | Stays in DFU after flash | "The firmware was written but the flight controller did not restart. Unplug it, wait a few seconds, and plug it back in without holding BOOT." |
| Verify | No reconnect | "The firmware was written, but the flight controller did not come back. Reconnect it and run `fpv-flasher verify`." |
| Verify | Wrong version after flash | "The flight controller reports version <X>, expected <Y>. The flash may not have taken effect." |

## Linux permissions and environment
`fpv-flasher permissions` checks and explains; it changes nothing without confirmation.
- `dfu-util` present and runnable.
- Access to the detected DFU device without sudo.
- Access to the detected serial port (commonly the `dialout` group).
- Whether ModemManager is running and may claim the FC's serial port.
- udev rule: generated from the **detected** device's IDs, shown in full before installing, preferring `TAG+="uaccess"` so no group change or re-login is needed. Explain the reload step.

## Technology
Python 3.12+, Typer, Rich, pyserial, platformdirs, pytest; an HTTP client only when the download phase is built. Dataclasses for models. External runtime dependency: `dfu-util` only. No GUI.

## Architecture
One module per concern, in three layers. The command line only displays and asks. Below it, `flash.py` (the flash) and `ops.py` (everything else) do the work and return plain data; they never print or prompt. A graphical front end uses the same two through `api.py`: it implements `ui.py`, runs a flash as a `FlashSession`, and gets everything it shows as typed data that `serialize.py` turns into JSON. A front end in another language runs the command line with `--json` instead. See `docs/frontend.md`.
```text
fpv-flasher/
├── pyproject.toml, README.md, LICENSE, config.example.toml
├── src/fpv_flasher/
│   ├── cli.py          # commands, prompts, display; no decisions
│   ├── api.py          # the way in for a front end: open_env, FlashSession
│   ├── jsonui.py       # --json: events out and answers in, one per line
│   ├── serialize.py    # everything shown, as plain data with a schema number
│   ├── flash.py        # the flash, in order: preflight, enter DFU, confirm, execute
│   ├── catalog.py      # releases for a board and made-to-order downloads from a build service
│   ├── net.py          # one HTTPS request (replaceable through Env.http)
│   ├── ops.py          # firmware offer and download, detect, passive listing and watching, backup, verify, history, permissions
│   ├── preflight.py    # stage A and stage B checks, the last look before the write
│   ├── execute.py      # carry out an approved plan: write, read back, reconnect, judge
│   ├── gate.py         # checks, their results, the rule for when a write is allowed
│   ├── plan.py         # blocks, erase ranges, the fixed flash plan, the plan as shown (PlanView)
│   ├── classify.py     # outcomes: transfer verdict, identity verdict, exit code (pure)
│   ├── model.py        # flash options, result and its facts, confirmation phrases, checklist
│   ├── control.py      # stop requests (Ctrl-C or a front end's stop button)
│   ├── devices.py      # Env (the seams to the outside), scan, select, wait for a mode
│   ├── ui.py           # what the workflow needs from a user interface; phases, questions, progress
│   ├── records.py      # last flash, history, known devices
│   ├── families.py     # what is specific to one firmware (Betaflight, INAV, ...)
│   ├── detect.py       # USB/DFU/serial enumeration from the system
│   ├── msp.py          # MSP identification, command-line session
│   ├── firmware.py     # HEX/BIN parsing, validation, target matching
│   ├── dfu.py          # dfu-util wrapper, memory layout, progress
│   ├── backup.py       # backup capture, storage and metadata
│   ├── system.py       # tool lookup, lock, sudo, udev, diagnostics
│   ├── messages.py     # user-facing message catalog
│   ├── profiles.py     # optional board profile loading
│   ├── profiles/       # built-in board profiles (data)
│   └── config.py       # config, paths, defaults
├── tests/              # simulated flight controller, stand-in dfu-util and sudo
│   └── fixtures/       # output captured from real devices (tools/capture_fixtures.sh)
├── tools/capture_fixtures.sh
└── docs/{installation.md,flashing.md,troubleshooting.md,profiles.md,frontend.md}
```

**Rules a front end cannot bend.**
- The typed confirmation is compared by the workflow. A user interface only passes on the text that was typed; it cannot answer "confirmed".
- A plan exists only after the gate passed, and stays inside the workflow. No front end supplies one.
- Stop requests go through `Control`. Before the write one request stops the flash; during the write two close together are needed; while waiting for the restart one skips the wait. Ctrl-C is the command line's way of making a request, not the only way.
- Administrator rights are asked for through `Env` (`authenticate`, `run_privileged`), so a front end without a terminal can supply its own prompt. Only `dfu-util` and the udev rule install ever run elevated.
- Once writing has begun, a failure to display something never changes what happens to the flight controller or the verdict.
- Watching for devices never opens one. Only the system's device list is read; a serial port is opened when the user asks what is on it, or flashes it.
- The workflow hands a front end data, not sentences for a terminal: phases, checks, a typed plan, questions with stable keys, progress with its run number, and a result whose facts carry a state a program can test.

**Firmware families.** Everything specific to one firmware lives in `families.py`: the identifier it reports over MSP, the command-line commands that save its settings, the command that restarts it into DFU mode (if confirmed), its version numbering and its release file names. Firmware without a confirmed restart command is asked for by hand; no command is guessed. Adding a firmware means adding one entry there.

**Records.** Every finished flash is appended to `history.jsonl` (one JSON object per line, with a schema number): time, result, message codes, file and hashes, blocks written, board and firmware before and after, USB serials, backup folder, tool version. After a verified flash the pair "serial in normal mode → serial in DFU mode" is remembered; a later flash from normal mode warns if the device that shows up in DFU mode on that USB port has a different serial.

## CLI
MVP:
- `fpv-flasher detect [--passive]`: list FCs, mode, and what could be identified; `--passive` opens nothing
- `fpv-flasher setup` (`ops.setup_report` / `ops.apply_setup`): first-time setup of the computer in one confirmation. Everything is derived from the machine: the package tool present, the group of the serial ports listed, the connected flight controller's USB identity. DFU access uses one class-based udev rule (`system.DFU_CLASS_RULE`, USB interface class FE subclass 01), not vendor IDs. Offered once automatically before the first `flash`/`wizard`/`manual` (marker `setup-offered` in the state folder).
- `fpv-flasher wizard` and `fpv-flasher manual`: one list of steps (`guided.STEPS`: find, firmware, check, backup, dfu, dfu_check, write, verify) run by one runner (`guided.Guide`), which drives `flash.Journey`, the same step methods `run_flash` calls in order. The wizard asks y/n before each step in order; the manual menu lets the user pick a step. `Guide.blocked()` refuses a step whose prerequisites are not done, so neither path can write before every preflight check, the backup and Stage B have passed. Verification is not a separately startable step: it always follows the write. Terminal only (`E_NEEDS_TERMINAL` with `--json`).
- `fpv-flasher firmware list` / `firmware download [--release R] [--board B] [--option O]` and `flash --release R`: releases for the connected board from the firmware family's build service (`families.py` names it; `catalog.py` talks to it through `Env.http`). The board, the installed version and the build features are read from the flight controller (MSP build info and build key); the downloaded file is checked against the service's checksum and then goes through the same preflight as any file
- Suitability checks (`suit.py`, pure; they warn and never block): manufacturer and processor against the build service's record, other versions of the board, features still offered in the chosen release, version direction, and the sensors the firmware detects before the flash compared with after it (`WRITTEN_SENSOR_MISSING`, exit code 3, when one is lost)
- `fpv-flasher watch`: show devices as they are plugged in, unplugged or change mode; opens nothing
- `fpv-flasher backup`
- `fpv-flasher flash --file FIRMWARE [--dry-run] [--full-erase] [--address ADDR] [--sudo]`
- `fpv-flasher verify`
- `fpv-flasher history`: earlier flashes done from this computer
- `fpv-flasher permissions`
- `fpv-flasher diagnose`: system, tools, devices, permissions; exportable report
- `fpv-flasher --json COMMAND`: the same commands for programs: one JSON event per line, answers read from standard input

Later: `firmware list/download` (cloud build), `restore`, interactive menu.

## Safety
Never start erasing or writing before the preflight gate has fully passed. Never auto-flash, auto-select among ambiguous devices or targets, flash an invalid file, pass HEX to `dfu-util`, hide the command being run, overwrite firmware files or backups, or claim success from an exit code alone. `--dry-run` runs the checks that are possible without restarting the FC (see the preflight gate) and writes nothing to the device. Destructive actions require confirmation.

## Logs
Logs go to the state directory and include commands, raw tool output, device details, file hashes, and results. Do not log anything beyond that. History and log-browsing commands are out of the MVP.

## Testing
- Unit tests: DFU listing and memory layout parsing, HEX/BIN validation and conversion, target matching, command construction, progress parsing, result classification, MSP framing, backup, every message in the catalog.
- **Fixtures come from real devices:** capture actual `dfu-util` output (listing, progress, the leave error, permission denied) and MSP replies from the test hardware, plus at least one layout string from a different MCU family to prove nothing is device-specific.
- Workflow tests use a fake `dfu-util` executable on `PATH` and a fake serial port.
- Preflight gate: one test per check proving that its failure blocks the flash and that the fake `dfu-util` is never called with a write command.
- Tests must never flash real hardware.
- A test asserts no device-specific constants exist in `src/` (no literal USB IDs, flash addresses, or `/dev` paths).

## Development phases
1. **Vertical slice (DFU path):** detect DFU device → local file → validate/convert → dry-run plan → flash → classify result. Confirms the hardware assumptions first.
2. **Normal-mode path:** serial/MSP identification, automatic reboot to DFU, port-path correlation, reconnect verification.
3. **Backup.**
4. **Read-back verification and erase options.**
5. **Messages, permissions, diagnostics** completed for every step.
6. **Docs and profiles.**
7. **Later:** cloud build download, restore, history, interactive menu.

## MVP
Detect → identify → backup if possible → local file → validate and convert → enter DFU → inspect device → show plan → confirm → flash → verify → checklist.

## UX example
```text
Flight controller: BETAFPVG473_V3 (reported by FC)
Profile:           Pavo 20 Pro II
Current firmware:  Betaflight 2025.12.2
New firmware:      betaflight_2026.6.2_..._BETAFPVG473_V3_....hex
Target check:      MATCH_LIKELY (file name, image strings)
Device:            USB port 1-4, serial 3559333A3235 (detected)
Flash region:      0x08000000, 452 KiB of 512 KiB (from device layout)
Erase:             written pages only; settings may be kept
Backup:            saved 2026-11-22_23-41
WARNING: Existing firmware will be erased.
Type FLASH to continue:
```

## Test hardware and field notes
These are observations from testing, kept as example profiles and troubleshooting notes. None of them is encoded in program logic.
- **Meteor75 Pro II:** board targets encountered were `BETAFPVG473` and `BETAFPVG473_V3`. In our test the V3 target booted but showed gyro/config issues, and the generic target worked. Recorded as a profile warning, not a compatibility guarantee.
- **Pavo 20 Pro II:** board target `BETAFPVG473_V3`; Betaflight 2026.6.2 tested. Passing the HEX file straight to `dfu-util` failed with a page/address error; flashing the converted binary worked. This is the origin of the "always convert HEX" rule.
- **The `objcopy` binary wipes settings.** The 2026.6.2 HEX for this board defines two blocks with a 24 KiB hole between them. `objcopy` filled the hole with zeros, so flashing that binary overwrote it. This is the origin of the "write only what the file defines" rule.

## Deliverables
Runnable project, source, `pyproject.toml`, README, installation/usage/troubleshooting/profile docs, tests, example config, example profiles, CLI help. Install via `pipx install .`; executable `fpv-flasher`.

## Developer instruction
Before coding, briefly present architecture, plan, risks, and the hardware-free test strategy; then implement the MVP with real code. Mark each feature as implemented, tested without hardware, tested with hardware, or experimental. Prioritize safety and correctness.
