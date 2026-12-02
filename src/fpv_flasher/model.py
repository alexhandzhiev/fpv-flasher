"""What goes into a flash and what comes out of it."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .classify import Outcome
from .gate import Check
from .messages import Rendered
from .msp import FcIdentity

CONFIRM_WORD = "FLASH"
# Starting in DFU mode means no identity, no target check and no backup: say so in the word typed.
CONFIRM_WORD_BLIND = "FLASH WITHOUT BACKUP"

CHECKLIST = [
    "Firmware version and board target are what you expect",
    "Gyro and accelerometer are detected and respond",
    "Setup tab: the 3D model moves the same way as the drone (board alignment)",
    "Receiver: link works and channels move correctly",
    "Ports: UARTs are assigned as before",
    "Modes: ARM and other switches",
    "Failsafe behaves as intended",
    "Motors: protocol, order and direction (propellers OFF)",
    "OSD elements",
    "VTX / video system",
    "GPS, if fitted",
    "No unexpected warnings or errors",
]


@dataclass(frozen=True)
class Advice:
    """One thing to have in order before a flash. `level` is "info", "warning" or "good"."""

    key: str
    title: str
    text: str
    level: str = "info"


_BEFORE = [
    Advice("props", "Propellers off", "Motors can spin while you check the flight controller afterwards."),
    Advice("exclusive", "Other programs closed",
           "Betaflight Configurator and serial monitors hold the port; only one program can use it."),
    Advice("cable", "USB data cable, plugged in directly",
           "Charge-only cables and hubs are the usual reason a flight controller is not found."),
    Advice("firmware", "Firmware built for this board",
           "The file is compared with what the flight controller reports; a mismatch is shown before you confirm."),
]
_RECOVERY = Advice("recovery", "If anything goes wrong",
                   "A failed flash cannot brick the board. Unplug it, hold BOOT while plugging it back in, "
                   "and flash again.", "good")


def briefing(opts: "FlashOptions | None" = None) -> list[Advice]:
    """What to have in order before a flash, with what the chosen options add."""
    items = list(_BEFORE)
    if opts is None or not opts.full_erase:
        items.append(Advice("settings", "Settings are backed up first",
                            "Saved to a folder before anything is written, and normally kept by the flash. "
                            "Not possible if the flight controller is already in DFU mode."))
    if opts is not None and opts.full_erase:
        items.append(Advice("full_erase", "Full-chip erase: all settings will be removed",
                            "You will have to set the flight controller up again. They are backed up first, unless it "
                            "is already in DFU mode.",
                            "warning"))
    if opts is not None and opts.sudo:
        items.append(Advice("sudo", "Administrator rights for dfu-util",
                            "You will be asked for your password. Only dfu-util runs with those rights.", "warning"))
    if opts is not None and opts.dry_run:
        items.append(Advice("dry_run", "Dry run", "Checks only: no backup, no restart into DFU mode, nothing written.",
                            "good"))
    items.append(_RECOVERY)
    return items


@dataclass
class FlashOptions:
    file: Path
    dry_run: bool = False
    full_erase: bool = False
    address: int | None = None
    sudo: bool = False
    readback: bool = False
    port_path: str | None = None
    with_dump: bool = False
    # Firmware for a board other than the one the flight controller reports is refused unless
    # this is set. Versions of one board differ in their chips, so the wrong one loses the gyro.
    other_board: bool = False
    # When the file was downloaded for this board: where from, and what was noticed about how
    # well it suits the board. Shown among the checks, and again before the confirmation.
    source: str = ""
    notices: tuple[Rendered, ...] = ()


_FACT_LABELS = {"tool": "Tool", "transfer": "Transfer", "readback": "Read-back", "restart": "Restart",
                "identity": "Firmware identity", "sensors": "Sensors", "configuration": "Configuration"}


@dataclass(frozen=True)
class Fact:
    """One thing established about a flash. `state` is a stable word for programs; `text`
    says the same to a person."""

    key: str    # "transfer", "readback", "restart", "identity", "configuration", "tool"
    state: str
    text: str

    @property
    def label(self) -> str:
        return _FACT_LABELS.get(self.key, self.key)


@dataclass
class FlashResult:
    outcome: Outcome | None  # None only while the flash is still under way
    checks: list[Check]
    facts: list[Fact] = field(default_factory=list)
    messages: list[Rendered] = field(default_factory=list)
    backup_dir: Path | None = None
    identity_before: FcIdentity | None = None
    identity_after: FcIdentity | None = None

    def fact(self, key: str, state: str, text: str) -> None:
        self.facts.append(Fact(key, state, text))

    def state(self, key: str) -> str | None:
        return next((fact.state for fact in self.facts if fact.key == key), None)

    @property
    def lines(self) -> list[tuple[str, str]]:
        """The facts as label and text, for display."""
        return [(fact.label, fact.text) for fact in self.facts]
