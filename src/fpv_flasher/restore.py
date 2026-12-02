"""Put the settings from a saved backup back on a flight controller, through its command line.

The settings are only stored by the final save command. Until then everything can be
dropped by leaving the command line, which is what happens on any problem and when the
user says no.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import backup as backup_mod
from .aftercheck import describe, differences, setting_lines
from .devices import Candidate, Env, wait_for_normal
from .families import CommandLine
from .firmware import sha256_file
from .messages import UserError
from .msp import FcIdentity

log = logging.getLogger(__name__)

AFTER_PREFIX = "after_restore_"
BEFORE_RESTORE = "before_restore"
# States of a restore.
ALREADY, CANCELLED, NOT_SAVED, RESTORED, DIFFERS, UNVERIFIED = (
    "already", "cancelled", "not_saved", "restored", "differs", "unverified")


@dataclass(frozen=True)
class SavedBackup:
    directory: Path
    created: str
    board: str
    firmware: str
    usb_serial: str
    before_restore: bool = False  # the copy a restore saved of the settings it was about to replace


def read_backup(directory: Path) -> SavedBackup | None:
    """What a backup folder says about itself; None when it is not a backup."""
    try:
        data = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    identity = data.get("identity") if isinstance(data.get("identity"), dict) else {}
    firmware = FcIdentity(variant=str(identity.get("variant", "")), version=str(identity.get("version", ""))).firmware
    return SavedBackup(directory, str(data.get("created", "")), str(data.get("board", "")), firmware,
                       str(data.get("usb_serial", "")), data.get("made") == BEFORE_RESTORE)


def list_backups(root: Path, board: str | None = None) -> list[SavedBackup]:
    """The backups stored on this computer, newest first; for one board when it is named."""
    try:
        folders = [path for path in root.iterdir() if path.is_dir()]
    except OSError:
        return []
    found = [saved for saved in map(read_backup, folders) if saved is not None]
    if board is not None:
        found = [saved for saved in found if saved.board == board]
    return sorted(found, key=lambda saved: (saved.created, saved.directory.name), reverse=True)


def load_settings(saved: SavedBackup, commands: CommandLine) -> str:
    """The backup's settings, proven to be the bytes that were saved."""
    file_name = commands.settings[0]
    path = saved.directory / file_name
    try:
        expected = json.loads((saved.directory / "metadata.json").read_text(encoding="utf-8"))["files"][file_name]
        if sha256_file(path) != expected:
            raise UserError("E_RESTORE_BACKUP_UNUSABLE", backup=saved.directory,
                            detail=f"{file_name} is not the file that was saved (it was changed or damaged)")
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise UserError("E_RESTORE_BACKUP_UNUSABLE", backup=saved.directory,
                        detail=f"{file_name} could not be read: {exc}") from None
    if not setting_lines(text):
        raise UserError("E_RESTORE_BACKUP_UNUSABLE", backup=saved.directory, detail=f"{file_name} holds no settings")
    return text


@dataclass(frozen=True)
class Preview:
    """What a restore would do, shown before anything is changed."""

    backup: SavedBackup
    board: str
    firmware_now: str
    safety_backup: Path          # the settings as they are now, saved first
    missing: list[str]           # lines of the backup that are not set now
    extra: list[str]             # lines set now that the backup does not have
    total: int                   # settings lines in the backup
    other_firmware: bool         # the backup was made with a different firmware version
    other_unit: bool             # the backup was made from a different flight controller


@dataclass(frozen=True)
class Rejected:
    line: str
    answer: str


@dataclass
class Result:
    state: str
    backup: SavedBackup | None = None
    safety_backup: Path | None = None
    sent: int = 0
    rejected: list[Rejected] = field(default_factory=list)
    detail: str = ""             # for DIFFERS: what is not as in the backup, in words
    after_file: Path | None = None


def _port_gone(env: Env, port_path: str) -> bool:
    try:
        return not any(port.port_path == port_path for port in env.list_serial())
    except Exception:  # noqa: BLE001 - the list changes under us while it restarts
        return True


def run(env: Env, chosen: Candidate, saved: SavedBackup, confirm: Callable[[Preview], bool],
        keep_rest: Callable[[list[Rejected]], bool],
        progress: Callable[[int, int], None] = lambda done, total: None,
        status: Callable[[str], None] = lambda text: None) -> Result:
    """Restore `saved` on the chosen flight controller. The caller holds the lock."""
    settings, identity = env.settings, chosen.identity
    commands = identity.family.command_line
    if commands is None or not (commands.settings and commands.save and commands.error_mark):
        raise UserError("E_RESTORE_UNSUPPORTED", firmware=identity.firmware)
    if saved.board != identity.board:
        raise UserError("E_RESTORE_OTHER_BOARD", backup_board=saved.board or "an unknown board",
                        board=identity.board, backup=saved.directory)
    wanted = load_settings(saved, commands)
    usb_serial = chosen.usb.serial if chosen.usb else ""
    file_name, read_command = commands.settings

    status("Reading the settings as they are now…")
    session = backup_mod.open_session(env.transport(chosen.serial.device), settings.cli_timeout, settings.cli_idle)
    try:
        # Whatever follows, the settings as they are now are on disk first.
        now = backup_mod.collect(session, False, commands)
        safety = backup_mod.save(settings.backup_dir, now, identity, chosen.port_path, usb_serial,
                                 BEFORE_RESTORE).directory
        missing, extra, total = differences(wanted, now[file_name])
        if not missing and not extra:
            return Result(ALREADY, saved, safety)
        preview = Preview(saved, identity.board, identity.firmware, safety, missing, extra, total,
                          other_firmware=bool(saved.firmware) and saved.firmware != identity.firmware,
                          other_unit=bool(saved.usb_serial and usb_serial) and saved.usb_serial != usb_serial)
        status("")
        if not confirm(preview):
            return Result(CANCELLED, saved, safety)

        lines = [line for line in setting_lines(wanted) if line != commands.save]
        rejected: list[Rejected] = []
        try:
            for number, line in enumerate(lines, 1):
                answer = session.apply(line)
                if commands.error_mark in answer:
                    rejected.append(Rejected(line, " ".join(answer.split())))
                progress(number, len(lines))
        except (TimeoutError, OSError, UserError) as exc:
            log.info("restore interrupted: %r", exc)
            raise UserError("E_RESTORE_INTERRUPTED", detail=str(exc) or type(exc).__name__, backup=safety) from None
        if rejected and not keep_rest(rejected):
            return Result(NOT_SAVED, saved, safety, len(lines), rejected)
        session.save(commands.save)
    finally:
        session.close()  # still in the command line: leaves it, which drops what was not saved

    result = Result(UNVERIFIED, saved, safety, len(lines), rejected)
    status("Waiting for the flight controller to restart…")
    for _ in range(12):  # it was just told to restart: let the old port go away first
        if _port_gone(env, chosen.port_path):
            break
        env.sleep(0.25)
    after_identity, device, _, _ = wait_for_normal(env, chosen.port_path, settings.reconnect_timeout)
    if after_identity is None:
        return result
    status("Reading the settings back…")
    try:
        check = backup_mod.open_session(env.transport(device), settings.cli_timeout, settings.cli_idle)
        try:
            after = check.command(read_command)
        finally:
            check.close()
    except (UserError, TimeoutError, OSError) as exc:
        log.info("settings not readable after the restore: %r", exc)
        return result
    wait_for_normal(env, chosen.port_path, settings.reconnect_timeout)  # reading them restarted it again
    if not setting_lines(after):
        return result
    try:
        result.after_file = safety / (AFTER_PREFIX + file_name)
        result.after_file.write_text(after, encoding="utf-8")
    except OSError as exc:
        log.info("could not save the settings read after the restore: %r", exc)
        result.after_file = None
    missing, extra, total = differences(wanted, after)
    if not missing and not extra:
        result.state = RESTORED
    else:
        result.state, result.detail = DIFFERS, describe(missing, extra, total)
    return result
