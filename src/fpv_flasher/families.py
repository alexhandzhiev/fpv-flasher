"""What is specific to one flight-controller firmware (Betaflight, INAV, ...), in one place.

Everything else in fpv-flasher works from what the device and the firmware file report. A
family only says how to talk to firmware that is already running: which command-line
commands save its settings, whether it can restart itself into DFU mode, how it numbers its
versions and how its release files are named.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class CommandLine:
    # (file name in the backup, command that produces it)
    backup: tuple[tuple[str, str], ...]
    dump: tuple[str, str] | None = None
    # Command that restarts the flight controller into DFU mode; None means "by hand".
    restart_to_dfu: str | None = None
    # Which of the backup's (file, command) pairs lists the settings that differ from the
    # firmware's defaults. Read again after a flash and compared. None means "not compared".
    settings: tuple[str, str] | None = None
    # Putting settings back: the command that stores them (the flight controller restarts),
    # and the text an answer contains when a line was not accepted. None means "not known",
    # and then settings are not written by this tool.
    save: str | None = None
    error_mark: str | None = None


@dataclass(frozen=True)
class Family:
    variant: str  # the identifier the firmware reports over MSP
    name: str
    command_line: CommandLine | None = None
    # Major version numbers from this value up are years counted from 2000.
    year_versions_from: int | None = None
    # Release file names, with named groups "version" and "target".
    file_name: re.Pattern[str] | None = None
    # Where this firmware's releases are listed and built to order; None means "nowhere known".
    build_service: str | None = None

    @property
    def restarts_to_dfu(self) -> bool:
        return self.command_line is not None and self.command_line.restart_to_dfu is not None

    def format_version(self, major: int, minor: int, patch: int) -> str:
        if self.year_versions_from is not None and major >= self.year_versions_from:
            return f"{2000 + major}.{minor}.{patch}"
        return f"{major}.{minor}.{patch}"


_SETTINGS = (("version.txt", "version"), ("diff_all.txt", "diff all"))
_DUMP = ("dump.txt", "dump")


def _common(restart_to_dfu: str | None = None) -> CommandLine:
    """The command line Betaflight and the firmware derived from it share."""
    return CommandLine(_SETTINGS, _DUMP, restart_to_dfu=restart_to_dfu, settings=_SETTINGS[1],
                       save="save", error_mark="###ERROR")


BETAFLIGHT = Family(
    variant="BTFL",
    name="Betaflight",
    command_line=_common(restart_to_dfu="bl"),
    year_versions_from=25,
    build_service="https://build.betaflight.com",
    file_name=re.compile(
        r"^betaflight_(?P<version>[^_]+)_(?P<mcu>[A-Z0-9]+)_(?P<target>[A-Z0-9_]+?)(?:_(?P<hash>[0-9a-f]{6,}))?$"
    ),
)
# INAV shares the settings commands. Its way into DFU mode has not been confirmed, so the
# user is asked to enter DFU mode by hand.
INAV = Family(variant="INAV", name="INAV", command_line=_common())

FAMILIES: tuple[Family, ...] = (BETAFLIGHT, INAV)


def family_for(variant: str) -> Family:
    """The family for what a flight controller reports. Unknown firmware gets the common
    settings commands for reading, no automatic restart into DFU mode, and no writing of settings."""
    for family in FAMILIES:
        if family.variant == variant:
            return family
    return Family(variant=variant, name=variant or "unknown firmware",
                  command_line=CommandLine(_SETTINGS, _DUMP, settings=_SETTINGS[1]))


def families_with_builds() -> list[Family]:
    return [family for family in FAMILIES if family.build_service]


def parse_file_name(stem: str) -> tuple[str | None, str | None]:
    """Best-effort (version, target) from a release file name. A hint only."""
    for family in FAMILIES:
        if family.file_name is not None:
            match = family.file_name.match(stem)
            if match:
                return match.group("version"), match.group("target")
    return None, None
