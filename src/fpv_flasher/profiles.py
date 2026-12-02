"""Optional board profiles: human-facing notes keyed by the board name the FC reports.

A profile may carry a friendly name, DFU-entry instructions and warnings. It can
never supply an address, size, USB ID, interface or serial, and it never selects
a target. The tool works fully without any profile.
"""

from __future__ import annotations

import logging
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

BUILTIN_DIR = Path(__file__).parent / "profiles"
_ALLOWED_KEYS = {"board", "name", "dfu_instructions", "notes", "warnings"}


@dataclass
class Profile:
    board: str
    name: str = ""
    dfu_instructions: str = ""
    notes: list[str] = field(default_factory=list)
    # each warning: {"firmware_target": "...", "text": "..."}; firmware_target is optional
    warnings: list[dict[str, str]] = field(default_factory=list)

    def warnings_for(self, firmware_target: str | None) -> list[str]:
        hits = []
        for warning in self.warnings:
            wanted = warning.get("firmware_target")
            if wanted is None or wanted == firmware_target:
                hits.append(warning.get("text", ""))
        return [text for text in hits if text]


def _load_file(path: Path) -> Profile | None:
    try:
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        log.warning("ignoring profile %s: %s", path, exc)
        return None
    board = raw.get("board")
    if not isinstance(board, str) or not board:
        log.warning("ignoring profile %s: no board name", path)
        return None
    unknown = set(raw) - _ALLOWED_KEYS
    if unknown:
        log.warning("profile %s: ignoring unsupported keys %s", path, sorted(unknown))
    return Profile(
        board=board,
        name=str(raw.get("name", "")),
        dfu_instructions=str(raw.get("dfu_instructions", "")),
        notes=[str(n) for n in raw.get("notes", [])],
        warnings=[dict(w) for w in raw.get("warnings", []) if isinstance(w, dict)],
    )


def load_profiles(user_dir: Path | None = None) -> dict[str, Profile]:
    """Built-in profiles, overridden by any in the user's config directory."""
    profiles: dict[str, Profile] = {}
    for directory in (BUILTIN_DIR, user_dir):
        if directory is None or not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.toml")):
            profile = _load_file(path)
            if profile:
                profiles[profile.board] = profile
    return profiles


def find_profile(board: str, user_dir: Path | None = None) -> Profile | None:
    return load_profiles(user_dir).get(board) if board else None
