"""Are the settings after a flash the ones saved before it? Read through the command line."""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from . import backup as backup_mod
from .devices import Env
from .families import CommandLine
from .messages import UserError

log = logging.getLogger(__name__)

AFTER_PREFIX = "after_flash_"
_SHOWN = 4


@dataclass(frozen=True)
class SettingsCheck:
    state: str   # "unchanged", "changed" or "not_checked"
    text: str
    detail: str = ""           # for "changed": what differs, in words
    after_file: Path | None = None


def setting_lines(text: str) -> list[str]:
    """The lines that set something. Comments carry the firmware version and build date, which
    are meant to change."""
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def differences(before: str, after: str) -> tuple[list[str], list[str], int]:
    """(lines only in the backup, lines only there now, number of lines in the backup)."""
    old, new = setting_lines(before), setting_lines(after)
    if old == new:
        return [], [], len(old)
    gone, came = Counter(old) - Counter(new), Counter(new) - Counter(old)
    return list(gone.elements()), list(came.elements()), len(old)


def _some(lines: list[str]) -> str:
    more = f" and {len(lines) - _SHOWN} more" if len(lines) > _SHOWN else ""
    return "; ".join(f"`{line}`" for line in lines[:_SHOWN]) + more


def describe(gone: list[str], came: list[str], total: int) -> str:
    parts = []
    if gone:
        parts.append(f"{len(gone)} of the {total} lines in the backup are not set any more: {_some(gone)}.")
    if came:
        parts.append(f"{len(came)} lines are new: {_some(came)}.")
    if not parts:
        parts.append("The same lines are there, in a different order.")
    return " ".join(parts)


def _not_checked(why: str, backup_dir: Path | None) -> SettingsCheck:
    return SettingsCheck("not_checked", f"NOT compared ({why}): go through the checklist below"
                         + (f". Backup: {backup_dir}" if backup_dir else ""))


def compare(env: Env, device: str, commands: CommandLine | None, backup_dir: Path | None) -> SettingsCheck:
    """Read the settings again and compare them with the backup taken before the flash.

    Reading them means entering the command line, and leaving it restarts the flight
    controller once more. Nothing here can fail a flash: what cannot be compared is said so.
    """
    if backup_dir is None:
        return _not_checked("no backup was taken before the flash", None)
    if commands is None or not commands.settings:
        return _not_checked("this firmware's settings commands are not known", backup_dir)
    file_name, command = commands.settings
    try:
        before = (backup_dir / file_name).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        log.info("backup not readable for the comparison: %r", exc)
        return _not_checked("the backup could not be read again", backup_dir)
    try:
        session = backup_mod.open_session(env.transport(device), env.settings.cli_timeout, env.settings.cli_idle)
        try:
            after = session.command(command)
        finally:
            session.close()
    except (UserError, TimeoutError, OSError) as exc:
        log.info("settings not readable after the flash: %r", exc)
        return _not_checked("the flight controller's command line did not answer after the flash", backup_dir)
    if not setting_lines(after):
        return _not_checked("the flight controller returned no settings", backup_dir)

    after_file: Path | None = backup_dir / (AFTER_PREFIX + file_name)
    try:
        after_file.write_text(after, encoding="utf-8")
    except OSError as exc:
        log.info("could not save the settings read after the flash: %r", exc)
        after_file = None
    gone, came, total = differences(before, after)
    if not gone and not came and setting_lines(before) == setting_lines(after):
        return SettingsCheck("unchanged", f"unchanged: all {total} settings lines are as in the backup "
                                          f"({backup_dir})", after_file=after_file)
    detail = describe(gone, came, total)
    return SettingsCheck("changed", f"CHANGED: {len(gone)} lines from the backup are gone, {len(came)} are new. "
                                    f"Backup: {backup_dir}", detail, after_file)
