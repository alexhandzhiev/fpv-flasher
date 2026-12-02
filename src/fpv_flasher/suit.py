"""Is this firmware a sensible choice for this flight controller? Pure functions: no devices, no network.

Nothing here knows any board. Each answer comes from comparing two things that were read:
what the flight controller reported before and after, or what it reports and what a build
service says.
"""

from __future__ import annotations

import re

from .messages import Rendered, render
from .msp import SENSOR_NAMES, FcIdentity

SAME, NEWER, BIG_STEP, OLDER, UNKNOWN = "same", "newer", "big_step", "older", "unknown"


def version_key(text: str) -> tuple[int, ...] | None:
    """The numbers of a version ("2026.6.2", "4.5.5", "2025.12.0-RC1") for comparing."""
    found = re.match(r"\s*v?(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(part or 0) for part in found.groups()) if found else None


def version_change(installed: str, new: str) -> str:
    """How `new` relates to `installed`. A big step is a change of the first two numbers:
    that is where firmware projects change the settings they keep."""
    old_key, new_key = version_key(installed), version_key(new)
    if old_key is None or new_key is None:
        return UNKNOWN
    if new_key == old_key:
        return SAME
    if new_key < old_key:
        return OLDER
    return BIG_STEP if new_key[:2] != old_key[:2] else NEWER


def version_note(installed: str, new: str) -> Rendered | None:
    change = version_change(installed, new)
    if change == OLDER:
        return render("W_DOWNGRADE", installed=installed, new=new)
    if change == BIG_STEP:
        return render("W_BIG_UPDATE", installed=installed, new=new)
    return None


def version_line(installed: str, new: str) -> str:
    words = {SAME: "the same version as now", NEWER: "a newer version of the same series",
             BIG_STEP: "a newer series", OLDER: "OLDER than what is installed"}
    change = version_change(installed, new)
    return f"{installed} → {new}: {words[change]}" if change in words else ""


def sensors_lost(before: FcIdentity | None, after: FcIdentity | None) -> tuple[str, ...] | None:
    """Sensors the old firmware found and the new one does not. None when either did not say."""
    if before is None or after is None or not before.sensors or not after.sensors:
        return None
    now = after.detected_sensors
    return tuple(name for name in SENSOR_NAMES if name in before.detected_sensors and name not in now)


def same_name(one: str, other: str) -> bool:
    return one.strip().upper() == other.strip().upper()


def variants(board: str, names: list[str]) -> list[str]:
    """Other boards whose name is this one with a suffix, or the reverse: "X", "X_V2", "X_V3"."""
    base = board.upper()
    found = []
    for name in names:
        other = name.upper()
        if other != base and (other.startswith(base + "_") or base.startswith(other + "_")
                              or other.rsplit("_", 1)[0] == base.rsplit("_", 1)[0] and "_" in other and "_" in base):
            found.append(name)
    return sorted(found)
