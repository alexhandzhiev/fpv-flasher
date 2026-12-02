"""Catalog of every message shown to the user.

Each message has three parts: what happened, the likely cause, and what to do
next. Codes are stable so documentation can refer to them.
"""

from __future__ import annotations

from dataclasses import dataclass

GENERIC_DFU_INSTRUCTIONS = (
    "Unplug the USB cable, hold the BOOT button on the flight controller, plug the cable back in, "
    "then release the button. If your board has BOOT pads instead of a button, check its manual."
)

NOTHING_CHANGED = "Nothing was changed on your flight controller."


@dataclass(frozen=True)
class Message:
    what: str
    why: str
    fix: str


@dataclass(frozen=True)
class Rendered:
    code: str
    what: str
    why: str
    fix: str

    @property
    def level(self) -> str:
        """"error", "warning" or "info", from the code's first letter."""
        return {"W": "warning", "I": "info"}.get(self.code[:1], "error")

    def plain(self) -> str:
        return f"{self.what}\nWhy: {self.why}\nWhat to do: {self.fix}"


CATALOG: dict[str, Message] = {
    # --- setup -----------------------------------------------------------
    "E_DFU_UTIL_MISSING": Message(
        "The flashing tool dfu-util is not installed.",
        "fpv-flasher uses dfu-util to talk to the flight controller's bootloader and could not find it.",
        "Install it with your package manager (on Ubuntu: sudo apt install dfu-util), then run this again. "
        "If it is installed in an unusual place, set dfu_util in the config file.",
    ),
    "E_DISK": Message(
        "Not enough room to work in {path}.",
        "{detail}",
        "Free some disk space or fix the folder's permissions, then run this again.",
    ),
    "E_LOCKED": Message(
        "Another fpv-flasher flash is already running.",
        "Two flashes at once could write to the wrong device.",
        "Wait for the other one to finish, then run this again. " + NOTHING_CHANGED,
    ),
    "W_DFU_UTIL_VERSION": Message(
        "This version of dfu-util has not been tested with fpv-flasher.",
        "Found {found}; fpv-flasher reads what dfu-util prints to judge a flash, and was tested with {tested}. "
        "With another version it may report a result as uncertain, or misjudge whether anything was changed.",
        "You can continue. If a flash ends as failed or uncertain, treat the firmware as possibly changed "
        "and flash again. Installing dfu-util {tested} removes the doubt.",
    ),
    "E_DFU_UTIL_BROKEN": Message(
        "The flashing tool dfu-util is installed but does not run.",
        "{path} did not answer a version request: {detail}",
        "Reinstall it (on Ubuntu: sudo apt install --reinstall dfu-util), or set dfu_util in the config "
        "file to a working copy. " + NOTHING_CHANGED,
    ),
    "E_SUDO_UNSAFE_TOOL": Message(
        "Refusing to run this copy of dfu-util with administrator rights.",
        "{path} {detail}, so a program without administrator rights could have replaced it.",
        "Install dfu-util with your package manager, or flash without --sudo after running: "
        "fpv-flasher permissions",
    ),
    "E_SUDO": Message(
        "Could not get administrator rights.",
        "You chose --sudo, but sudo did not accept the request.",
        "Run the command again and enter your password, or set up device access with: fpv-flasher permissions",
    ),
    "E_CONFIG": Message(
        "The config file has a problem.",
        "{file}: {detail}",
        "Fix or delete that line (see config.example.toml), then run this again. " + NOTHING_CHANGED,
    ),
    "E_CHECK_CRASHED": Message(
        "The check \"{check}\" could not be completed.",
        "fpv-flasher hit an unexpected problem while checking: {detail}",
        "Run this again. If it repeats, the log file has the details. " + NOTHING_CHANGED,
    ),
    # --- detection -------------------------------------------------------
    "E_SERIAL_LOST": Message(
        "The connection to {port} was lost.",
        "The flight controller restarted or was unplugged, or another program disturbed the port.",
        "Check the cable, wait a few seconds for the flight controller to start, and run this again.",
    ),
    "E_NO_DEVICE": Message(
        "No flight controller found.",
        "Nothing connected by USB looks like a flight controller, in normal mode or in DFU mode.",
        "Check that the USB cable carries data (not charge-only), try another port, and connect "
        "directly rather than through a hub.",
    ),
    "E_NO_ACCESS_SERIAL": Message(
        "A device is connected on {port}, but this user is not allowed to open it.",
        "Linux restricts serial ports to certain users.",
        "Run: fpv-flasher permissions   to see the fix.",
    ),
    "E_NO_ACCESS_DFU": Message(
        "The flight controller is in DFU mode, but this user is not allowed to access it.",
        "Linux restricts raw USB access unless a udev rule grants it.",
        "Run: fpv-flasher permissions   to set up access, or run the flash again with --sudo.",
    ),
    "E_PORT_BUSY": Message(
        "The port {port} is in use by another program.",
        "Only one program can talk to the flight controller at a time.",
        "Close Betaflight Configurator or any serial monitor and try again.",
    ),
    "E_MULTIPLE": Message(
        "Found {count} possible flight controllers and none was chosen.",
        "fpv-flasher never guesses which device to flash.",
        "Unplug the ones you are not flashing, or choose one with --port-path (see: fpv-flasher detect).",
    ),
    "E_NO_MSP": Message(
        "The device on {port} did not answer as a flight controller.",
        "It may still be starting up, it may be busy, or it may not be running Betaflight.",
        "Wait a few seconds and try again. If it keeps failing, unplug and reconnect it.",
    ),
    "E_NO_USB_PATH": Message(
        "Could not tell which USB port {port} is connected to.",
        "The flight controller is recognised again after it restarts into DFU mode by its USB port, "
        "and the system did not report one for this serial port.",
        "Connect it directly by USB (not through a network or Bluetooth serial link) and run this again. "
        + NOTHING_CHANGED,
    ),
    "E_UNKNOWN_PORT_PATH": Message(
        "No flight controller is connected at USB port {port_path}.",
        "The value given to --port-path does not match any connected device.",
        "Run: fpv-flasher detect   to see the connected devices and their USB ports.",
    ),
    # --- backup ----------------------------------------------------------
    "W_DFU_NO_BACKUP": Message(
        "The flight controller is in DFU mode, so its settings cannot be saved and its board type cannot be checked.",
        "In DFU mode only the bootloader is running; it does not know the board name or the settings.",
        "If you want a backup and a board check, unplug it, reconnect it normally and run this again.",
    ),
    "E_BACKUP_FAILED": Message(
        "Could not save a backup of the flight controller's settings.",
        "{detail}",
        "Unplug and reconnect the flight controller, then run this again.",
    ),
    # --- firmware --------------------------------------------------------
    "E_FILE_MISSING": Message(
        "The firmware file {file} could not be read.",
        "{detail}",
        "Check the path and that you are allowed to read the file.",
    ),
    "E_FILE_TYPE": Message(
        "{file} is not a firmware file fpv-flasher understands.",
        "Only .hex and .bin firmware files are supported.",
        "Download the .hex file for your board from Betaflight or the manufacturer.",
    ),
    "E_HEX_CORRUPT": Message(
        "{file} is damaged: {detail}.",
        "The file was probably cut short or changed during download.",
        "Download the firmware again.",
    ),
    "E_HEX_AS_BIN": Message(
        "{file} is named .bin but contains HEX text.",
        "Writing HEX text as raw data would put garbage on the flight controller.",
        "Rename the file to end in .hex and run this again.",
    ),
    "E_BIN_EMPTY": Message(
        "{file} is empty.",
        "The download probably failed.",
        "Download the firmware again.",
    ),
    "E_BAD_ADDRESS": Message(
        "The address {address} is not valid.",
        "An address must be a number such as the start of flash memory, written in hex (0x...) or decimal.",
        "Leave --address out to let fpv-flasher work it out from the device.",
    ),
    "E_ADDRESS_WITH_HEX": Message(
        "--address cannot be used with a .hex file.",
        "A HEX file already says where its data belongs, and fpv-flasher uses that.",
        "Remove --address and run this again.",
    ),
    "E_NO_FIT": Message(
        "This firmware needs {need} but the flight controller has {have} of writable flash at that address.",
        "It is probably built for a different board.",
        "Get the firmware built for the board your flight controller reports.",
    ),
    "E_TARGET_MISMATCH": Message(
        "This firmware is for {firmware_target}, but the flight controller reports board {board}.",
        "Boards with similar names, and versions of one board, carry different chips. Firmware for "
        "another one usually runs but cannot find the gyro, so the drone will not fly.",
        "Use firmware for {board}: `fpv-flasher flash --release latest` picks it. Only if the board's "
        "manufacturer names {firmware_target} for your flight controller, add --other-board.",
    ),
    "W_TARGET_MISMATCH": Message(
        "The flight controller reports board {board}, but this firmware is for {firmware_target}. "
        "You allowed it with --other-board.",
        "Firmware for another board usually runs but cannot find the gyro. After the flash, the sensors "
        "are compared with the ones detected now.",
        "Type FLASH only if the board's manufacturer names {firmware_target} for your flight controller.",
    ),
    "W_TARGET_UNKNOWN": Message(
        "Could not confirm that this firmware is for board {board}.",
        "Neither the file name nor the file contents name the board.",
        "Check where the file came from. Type FLASH only if you are sure it is for this board.",
    ),
    # --- preflight -------------------------------------------------------
    "E_PREFLIGHT": Message(
        "Not ready to flash: {failed} of {total} checks failed.",
        "{detail}",
        "Fix the problem listed above and run this again. " + NOTHING_CHANGED,
    ),
    "E_PREFLIGHT_DFU": Message(
        "Not ready to flash: {failed} of {total} checks failed.",
        "{detail}",
        "Fix the problem listed above and run this again. " + NOTHING_CHANGED
        + " Unplug and reconnect it to return to normal use.",
    ),
    # --- entering DFU ----------------------------------------------------
    "E_NOT_IN_DFU": Message(
        "You're not in DFU mode.",
        "The flight controller was asked to restart into DFU mode but did not appear there within {timeout} seconds.",
        "Check the DFU mode instructions for your drone or flight controller, put it in DFU mode by hand, "
        "and run this again. {instructions}",
    ),
    "I_MANUAL_DFU": Message(
        "This firmware cannot be restarted into DFU mode automatically.",
        "Automatic restart is only known to work with Betaflight.",
        "Put the flight controller in DFU mode now. {instructions}",
    ),
    # --- DFU inspection --------------------------------------------------
    "E_DFU_GONE": Message(
        "The flight controller is no longer visible in DFU mode on USB port {port_path}.",
        "It was unplugged, restarted, or moved to another USB port.",
        "Reconnect it in DFU mode on the same port and run this again. " + NOTHING_CHANGED,
    ),
    "E_NO_LAYOUT": Message(
        "This device does not describe its flash memory, so the firmware cannot be checked against it.",
        "Its bootloader is not a type fpv-flasher supports (it reports no memory layout).",
        "This device cannot be flashed with fpv-flasher. " + NOTHING_CHANGED,
    ),
    "E_LAYOUT_UNUSUAL": Message(
        "This device describes its memory in a way fpv-flasher does not handle.",
        "Its erase pages are not aligned, power-of-two sizes ({layout}), so it is not possible to work out "
        "safely which pages a write would erase.",
        "Flash this device with its manufacturer's tool. " + NOTHING_CHANGED,
    ),
    "E_NO_ALT": Message(
        "The firmware wants to be written at {address}, but this flight controller has no writable flash there.",
        "The firmware is probably built for a different kind of chip.",
        "Get the firmware built for the board your flight controller reports. " + NOTHING_CHANGED,
    ),
    "E_ADDRESS_AMBIGUOUS": Message(
        "Could not work out where in memory to write this .bin file.",
        "A .bin file does not say where it belongs, and this device has {count} writable memory areas.",
        "Use the .hex version of the firmware instead, or give the address with --address.",
    ),
    "E_IMAGE_CHANGED": Message(
        "The prepared firmware file changed after it was checked.",
        "Something modified {file} while fpv-flasher was running, or it could not be stored.",
        "Run this again. " + NOTHING_CHANGED,
    ),
    # --- flashing --------------------------------------------------------
    "E_FLASH_NOT_STARTED": Message(
        "The flash could not start.",
        "dfu-util stopped before erasing or writing anything: {detail}",
        "Check the connection and run this again. " + NOTHING_CHANGED,
    ),
    "E_ERASE_INTERRUPTED": Message(
        "The full-chip erase did not finish.",
        "It stopped after the erase had been requested: {detail}",
        "Assume the firmware and settings on the flight controller are gone or incomplete. It is not "
        "damaged. Put it in DFU mode and run the flash again. {instructions}",
    ),
    "E_WRITE_PHASE_CRASH": Message(
        "fpv-flasher hit an unexpected problem after writing had started.",
        "{detail}",
        "What is on the flight controller is unknown. Reconnect it and run: fpv-flasher verify   "
        "If it does not start, put it in DFU mode and flash again. {instructions}",
    ),
    "E_STILL_RUNNING": Message(
        "dfu-util could not be stopped and may still be writing.",
        "It runs with administrator rights (--sudo), and the request to stop it was not honoured.",
        "Wait a minute before unplugging. Then put the flight controller in DFU mode and flash again. "
        "{instructions}",
    ),
    "W_WAIT_STOPPED": Message(
        "You stopped the wait for the flight controller to restart.",
        "The firmware transfer had already finished; only the check afterwards was skipped.",
        "Reconnect the flight controller if needed, then run: fpv-flasher verify",
    ),
    "I_STOPPED_IN_DFU": Message(
        "Stopped. No firmware was written.",
        "You pressed Ctrl-C before the flash began.",
        NOTHING_CHANGED + " It is in DFU mode: unplug and reconnect it to return to normal use.",
    ),
    "E_FLASH_INTERRUPTED": Message(
        "The connection dropped while writing the firmware.",
        "The cable moved, the port lost power, or the flight controller restarted: {detail}",
        "The flight controller now has incomplete firmware but is not damaged. "
        "Put it in DFU mode and run the flash again. {instructions}",
    ),
    "E_STALL": Message(
        "Flashing stopped making progress for {timeout} seconds.",
        "The USB connection is probably unreliable.",
        "Check the cable and port. The flight controller may have incomplete firmware but is not damaged. "
        "Put it in DFU mode and run the flash again. {instructions}",
    ),
    "W_INTERRUPT_GUARD": Message(
        "Flashing is in progress.",
        "Stopping now leaves incomplete firmware on the flight controller (recoverable, but it will not start).",
        "Wait for it to finish. To stop anyway, press Ctrl-C again within {window} seconds.",
    ),
    "E_CANCELLED_DURING": Message(
        "Flashing was stopped part-way.",
        "You pressed Ctrl-C twice.",
        "The flight controller now has incomplete firmware but is not damaged. "
        "Put it in DFU mode and run the flash again. {instructions}",
    ),
    "I_STOPPED_EARLY": Message(
        "Stopped. No firmware was written.",
        "You stopped before the flash began.",
        NOTHING_CHANGED + " {detail}",
    ),
    "W_TRANSFER_UNCONFIRMED": Message(
        "The flight controller restarted, but the write was not confirmed in the usual way.",
        "dfu-util did not report the write as it normally does, so it is not certain the whole firmware arrived.",
        "Go through the pre-flight checklist with extra care. To be sure, flash again; "
        "adding --readback compares what was written with the file.",
    ),
    "E_BACKUP_IN_DFU": Message(
        "The settings cannot be read while the flight controller is in DFU mode.",
        "In DFU mode only the bootloader runs; the firmware that holds the settings is not running.",
        "Unplug and reconnect the flight controller without holding BOOT, then run this again.",
    ),
    "E_RESTORE_IN_DFU": Message(
        "The settings cannot be put back while the flight controller is in DFU mode.",
        "In DFU mode only the bootloader runs; the firmware that holds the settings is not running.",
        "Unplug and reconnect the flight controller without holding BOOT, then run this again.",
    ),
    "E_NO_BACKUP": Message(
        "There is no backup for the board {board} on this computer.",
        "Backups are kept in {folder}, and none of them was made from this board.",
        "To use a backup from somewhere else, name its folder with --backup. " + NOTHING_CHANGED,
    ),
    "E_RESTORE_BACKUP_UNUSABLE": Message(
        "The backup in {backup} cannot be used.",
        "{detail}.",
        "Choose another backup. " + NOTHING_CHANGED,
    ),
    "E_RESTORE_OTHER_BOARD": Message(
        "This backup is from the board {backup_board}, and the flight controller connected is {board}.",
        "Settings name pins and chips of the board they were saved from; on another board they can "
        "switch off the gyro or the receiver.",
        "Choose a backup made from {board}. " + NOTHING_CHANGED,
    ),
    "E_RESTORE_UNSUPPORTED": Message(
        "fpv-flasher does not know how to write settings to {firmware}.",
        "For this firmware the commands that store settings and report a refused line are not known.",
        "Use the firmware's own app to restore settings. " + NOTHING_CHANGED,
    ),
    "E_RESTORE_INTERRUPTED": Message(
        "Putting the settings back was interrupted, and nothing was stored.",
        "{detail}. Settings are only stored by the last command, which was not sent.",
        "Unplug and reconnect the flight controller: it starts with the settings it had before. "
        "They are also saved in {backup}. Then run this again.",
    ),
    "I_CANCELLED_BEFORE": Message(
        "Cancelled. No firmware was written.",
        "You did not confirm the flash.",
        NOTHING_CHANGED + " {detail}",
    ),
    # --- verification ----------------------------------------------------
    "E_READBACK_DIFF": Message(
        "The data read back from the flight controller does not match the firmware file.",
        "The write did not complete correctly.",
        "Do not fly. The flight controller is still in DFU mode: run the flash again. If it repeats, "
        "try another cable or USB port. {instructions}",
    ),
    "W_READBACK_UNAVAILABLE": Message(
        "The firmware could not be read back for comparison.",
        "The read did not complete: {detail}",
        "Verification continues by checking the version after restart.",
    ),
    "W_STAYS_DFU": Message(
        "The firmware was written, but the flight controller did not restart.",
        "It is still in DFU mode.",
        "Unplug it, wait a few seconds, and plug it back in without holding BOOT. Then run: fpv-flasher verify",
    ),
    "W_UNCONFIRMED_NO_RESTART": Message(
        "The write could not be confirmed, and the flight controller did not restart.",
        "dfu-util did not report the write in the usual way, so it is not known what is on the flight controller.",
        "Put it in DFU mode and run the flash again. {instructions}",
    ),
    "W_IDENTITY_UNVERIFIED": Message(
        "The firmware was written and the flight controller restarted, but it could not be confirmed "
        "that it now runs the new firmware.",
        "What it reports now cannot be told apart from what it reported before the flash.",
        "This happens when the same version is flashed again from a file that does not carry the build key "
        "the flight controller reports. To be certain, flash with --readback, "
        "which compares the flash contents with the file.",
    ),
    "W_LAST_FLASH_UNFINISHED": Message(
        "The last flash on this computer started but its result was never recorded.",
        "fpv-flasher was stopped or closed while writing.",
        "If the flight controller does not behave as expected, put it in DFU mode and flash again.",
    ),
    "W_DFU_SERIAL_CHANGED": Message(
        "This may not be the device that was flashed from this USB port before.",
        "In DFU mode it reports serial {now}; at the last verified flash of this flight controller "
        "it reported {before}.",
        "Make sure only the flight controller you mean to flash is connected to that port. "
        "If you replaced its processor or board, this is expected.",
    ),
    "W_NO_RECONNECT": Message(
        "The firmware was written, but the flight controller did not come back within {timeout} seconds.",
        "It may need to be reconnected by hand, or the new firmware may not start on this board.",
        "Unplug and reconnect it, then run: fpv-flasher verify",
    ),
    "W_VERSION_MISMATCH": Message(
        "The flight controller reports {reported}, but {expected} was expected.",
        "The flash may not have taken effect, or the file name does not match its contents.",
        "Run: fpv-flasher verify   after reconnecting. If it still differs, flash again.",
    ),
    "W_BOARD_CHANGED": Message(
        "The flight controller now reports board {reported}; before the flash it reported {expected}.",
        "The firmware you flashed is built for a different board target.",
        "Check sensors and outputs carefully. If this was not intended, flash the firmware for {expected}.",
    ),
    "W_MODEMMANAGER": Message(
        "ModemManager is running on this computer.",
        "It can open a flight controller's serial port by itself and get in the way.",
        "If connections are unreliable, run: fpv-flasher permissions   for a rule that tells it to ignore the flight controller.",
    ),
    "I_NO_LAST_FLASH": Message(
        "There is no earlier flash to compare against.",
        "fpv-flasher has not flashed anything on this computer yet, or its records were removed.",
        "The identity shown above is what the flight controller reports now.",
    ),
    "I_NO_RECORD_FOR_DEVICE": Message(
        "There is no earlier flash of this flight controller to compare against.",
        "The flashes recorded on this computer were of other flight controllers.",
        "The identity shown above is what the flight controller reports now.",
    ),
    # --- firmware from a build service -----------------------------------
    "E_NETWORK": Message(
        "Could not reach {host}.",
        "{detail}",
        "Check the internet connection and run this again. A firmware file you already have can be "
        "flashed without a connection: fpv-flasher flash --file <file>. " + NOTHING_CHANGED,
    ),
    "E_SERVICE": Message(
        "{host} gave an answer fpv-flasher cannot use.",
        "{detail}",
        "Try again in a few minutes. If it keeps happening, download the firmware with the firmware's own "
        "configurator and flash it with: fpv-flasher flash --file <file>. " + NOTHING_CHANGED,
    ),
    "E_NO_FIRMWARE_SOURCE": Message(
        "fpv-flasher does not know where to get {firmware} firmware.",
        "Only firmware whose project runs a public build service can be listed and downloaded.",
        "Download the file from the firmware's own website, then run: fpv-flasher flash --file <file>",
    ),
    "E_BOARD_NEEDED": Message(
        "The board is not known, so no firmware can be chosen for it.",
        "{detail}",
        "Reconnect the flight controller without holding BOOT so it can say what it is, or name the board "
        "yourself with --board (the name `fpv-flasher detect` showed before).",
    ),
    "E_BOARD_NOT_LISTED": Message(
        "{host} has no firmware for a board named {board}.",
        "The flight controller runs a build that was made elsewhere, or the board name is spelled differently there.",
        "Get the firmware from the board's manufacturer, then run: fpv-flasher flash --file <file>. "
        + NOTHING_CHANGED,
    ),
    "E_RELEASE_UNKNOWN": Message(
        "There is no release {release} for {board}.",
        "Available: {available}.",
        "Run: fpv-flasher firmware list   to see them, then name one with --release.",
    ),
    "E_RELEASE_WITHDRAWN": Message(
        "Release {release} was withdrawn by its developers.",
        "A release is withdrawn when a serious problem was found in it.",
        "Choose another one: fpv-flasher firmware list",
    ),
    "E_BUILD_FAILED": Message(
        "The build service could not build {release} for {board}.",
        "It reported: {detail}",
        "Its log is at {log}. If you passed --option, check the spelling of each option; otherwise try "
        "another release. " + NOTHING_CHANGED,
    ),
    "E_BUILD_TIMEOUT": Message(
        "The firmware was not ready after {timeout} seconds.",
        "The build service is busy or the build is stuck in its queue.",
        "Run the same command again in a few minutes; a finished build is handed out at once. "
        + NOTHING_CHANGED,
    ),
    "E_DOWNLOAD_CORRUPT": Message(
        "The downloaded firmware does not match what the build service says it built.",
        "{detail}",
        "Run the same command again. The damaged download was not kept. " + NOTHING_CHANGED,
    ),
    "E_SETUP_FAILED": Message(
        "Setting up this computer stopped at: {step}.",
        "This command did not succeed: sudo {command}",
        "Run that command yourself to see what it says, then run `fpv-flasher setup` again. "
        "What was already done stays done.",
    ),
    "E_NEEDS_TERMINAL": Message(
        "The wizard and the manual menu need a terminal to ask you questions.",
        "With --json there is nobody to answer them.",
        "Run it without --json. For a program, use `fpv-flasher --json flash`.",
    ),
    "E_FILE_OR_RELEASE": Message(
        "Say which firmware to flash.",
        "{detail}",
        "Use --file <file> for a firmware file you have, or --release <version> (or --release latest) "
        "to download one. To see what exists for your board: fpv-flasher firmware list",
    ),
    "W_DOWNGRADE": Message(
        "This firmware ({new}) is older than what the flight controller runs now ({installed}).",
        "Going back to an older version usually resets settings, and the older version cannot always "
        "read a backup taken from the newer one.",
        "Continue only if you mean to go back. Expect to set the flight controller up again.",
    ),
    "W_BIG_UPDATE": Message(
        "This is a step to a newer firmware series ({installed} to {new}).",
        "Between series, settings are often renamed or reset, so some of yours may not survive.",
        "Keep the backup, and go through every tab of the configurator after the flash. Lines of the "
        "backup that the new version rejects have to be set again by hand.",
    ),
    "W_UNSTABLE_RELEASE": Message(
        "{release} is a development version, not a finished release.",
        "Its developers mark it \"{kind}\": it is built from work in progress and may have faults.",
        "For flying, choose a stable release: fpv-flasher firmware list",
    ),
    "W_TARGET_DIFFERS": Message(
        "The build service's board {board} does not look like the board connected.",
        "{detail}",
        "A different board can share a name. Do not flash this unless the board's manufacturer names "
        "this firmware for your flight controller.",
    ),
    "I_BOARD_VARIANTS": Message(
        "There are other versions of this board: {variants}.",
        "The flight controller reports {board}, so firmware for {board} is used. Firmware for another "
        "version of the board can leave the gyro or other parts not working.",
        "Nothing to do if the flight controller works now. If its manufacturer names a different one "
        "for your hardware revision, ask for it with --board and allow it with --other-board.",
    ),
    "W_FEATURE_MISSING": Message(
        "Release {release} does not offer a feature the flight controller has now: {features}.",
        "That part of the firmware was removed or renamed in this release, so it will not be built in.",
        "If you use it, choose another release, or name its replacement with --option.",
    ),
    "W_NO_GYRO_NOW": Message(
        "The firmware running now does not detect a gyro.",
        "Either the gyro is faulty, or the firmware installed now is for a different version of this board.",
        "Firmware for the board name reported now will probably not detect it either. Find the right "
        "firmware for your hardware revision with the board's manufacturer.",
    ),
    "I_ALREADY_INSTALLED": Message(
        "This firmware is already on the flight controller: {firmware}, the same build.",
        "The build key the flight controller reports is in the file.",
        "Flashing it again changes nothing if all goes well. You are asked before it is done; afterwards "
        "the firmware, sensors and settings are compared with what they are now.",
    ),
    "I_SAME_BUILD": Message(
        "This is the same firmware that was on the flight controller before: {firmware} for {board}, "
        "the same build.",
        "The flight controller reports the same build key, version, board, build date and features as "
        "before the flash, and that build key is in the file. {detail}",
        "Nothing to do. Go through the checklist before flying, as after any flash.",
    ),
    "W_SETTINGS_CHANGED": Message(
        "The settings are not the same as before the flash.",
        "{detail}",
        "A different firmware version often resets or renames settings. Compare {after} with the backup "
        "in {backup}. To put the backup's settings back, run `fpv-flasher restore`: it shows what would "
        "change and asks first. Check everything on the checklist before flying.",
    ),
    "W_SENSOR_LOST": Message(
        "The new firmware does not detect the {sensors}, which the old firmware did.",
        "The firmware was written and runs, but it is very likely built for a different version of "
        "this board. The drone must not be flown like this.",
        "Flash firmware for the board name the flight controller reported before ({board}); the version "
        "you had was {firmware}. Then restore your settings from the backup.",
    ),
    "W_DEFAULT_OPTIONS": Message(
        "This firmware is built with the standard set of features, not the set your flight controller has now.",
        "{detail}",
        "Check that the list above includes your receiver's protocol and your video system before flashing. "
        "Name the features yourself with --option if it does not.",
    ),
    "E_INTERNAL": Message(
        "fpv-flasher hit an unexpected problem.",
        "{detail}",
        "Details are in the log file: {log}. If a flash was running, reconnect the flight controller and run: fpv-flasher verify",
    ),
}


class _Blank(dict):
    def __missing__(self, key: str) -> str:
        return ""


def render(code: str, **params: object) -> Rendered:
    message = CATALOG[code]
    values = _Blank({k: str(v) for k, v in params.items()})

    def fmt(text: str) -> str:
        return " ".join(text.format_map(values).split())

    return Rendered(code, fmt(message.what), fmt(message.why), fmt(message.fix))


class UserError(Exception):
    """An expected problem, explained to the user through the catalog."""

    def __init__(self, code: str, **params: object) -> None:
        self.code = code
        self.params = params
        self.rendered = render(code, **params)
        super().__init__(self.rendered.what)
