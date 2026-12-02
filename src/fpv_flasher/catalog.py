"""Firmware from a family's build service: which releases exist for a board, and fetching one.

Nothing about a board is known here in advance. The board name, the installed version and
the features the firmware was built with all come from the flight controller; the releases
and the file come from the service. A build service makes each file to order from a list of
features (receiver protocol, video system, ...), so "the same firmware in another version"
means asking for the features the flight controller reports it has now.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlsplit

from .devices import Env
from .families import Family
from .firmware import sha256_bytes
from .messages import Rendered, UserError
from .suit import same_name, variants

log = logging.getLogger(__name__)

LATEST = "latest"
# How the service marks a build as made to order, and a build that is still under way.
_CLOUD_BUILD = "CLOUD_BUILD"
_WAITING = ("pending", "queued", "processing", "building")
_POLL_SECONDS = 3.0
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,150}\.(hex|bin)$")

FROM_DEVICE, FROM_DEFAULTS, FROM_USER = "device", "defaults", "given"
_SOURCE_WORDS = {FROM_DEVICE: "as on the flight controller now", FROM_DEFAULTS: "the service's standard set",
                 FROM_USER: "as named"}


@dataclass(frozen=True)
class Release:
    name: str
    kind: str       # as the service names it: "Stable", "Unstable", ...
    date: str
    withdrawn: bool = False

    @property
    def stable(self) -> bool:
        return self.kind.lower() == "stable"


@dataclass(frozen=True)
class Download:
    path: Path
    board: str
    release: str
    options: tuple[str, ...]
    options_source: str  # FROM_DEVICE, FROM_DEFAULTS or FROM_USER
    sha256: str
    key: str             # the service's name for this build
    reused: bool = False  # the same file was already here
    verified: bool = False  # the file's checksum equals the one the service published
    port_path: str = ""   # the flight controller it was chosen for, when one was asked
    notes: tuple[Rendered, ...] = ()  # what was noticed about how well it suits the board

    @property
    def source(self) -> str:
        return (f"{self.release} for {self.board}, features {_SOURCE_WORDS.get(self.options_source, '')}, "
                + ("checksum matches the build service's" if self.verified else "no checksum published"))


@dataclass(frozen=True)
class Target:
    """What the service says about a board."""

    name: str
    manufacturer: str = ""
    mcu: str = ""
    group: str = ""                  # the service's support tier, when it names one
    relatives: tuple[str, ...] = ()  # other versions of the same board


Status = Callable[[str], None]


def service(family: Family) -> str:
    if not family.build_service:
        raise UserError("E_NO_FIRMWARE_SOURCE", firmware=family.name)
    return family.build_service.rstrip("/")


def _host(base: str) -> str:
    return urlsplit(base).hostname or base


def _get(env: Env, base: str, path: str, body: object = None) -> tuple[int, bytes]:
    data = json.dumps(body).encode() if body is not None else None
    return env.http(base + path, data, env.settings.network_timeout)


def _json(env: Env, base: str, path: str, body: object = None, missing: object = None) -> object:
    """The service's JSON answer. A 404 gives `missing` when one is supplied."""
    status, data = _get(env, base, path, body)
    if status == 404 and missing is not None:
        return missing
    if status not in (200, 201, 202):
        raise UserError("E_SERVICE", host=_host(base), detail=f"It answered {path} with HTTP status {status}.")
    try:
        return json.loads(data)
    except ValueError:
        raise UserError("E_SERVICE", host=_host(base), detail=f"Its answer to {path} is not readable data.") from None


def _when(release: Release) -> datetime:
    for pattern in ("%d-%b-%Y %H:%M", "%d-%b-%Y"):
        try:
            return datetime.strptime(release.date, pattern)
        except ValueError:
            continue
    return datetime.min


def releases(env: Env, family: Family, board: str) -> list[Release]:
    """Every release the service offers for this board, newest first."""
    base = service(family)
    answer = _json(env, base, f"/api/targets/{quote(board, safe='')}", missing={})
    listed = answer.get("releases") if isinstance(answer, dict) else None
    if not isinstance(listed, list) or not listed:
        raise UserError("E_BOARD_NOT_LISTED", host=_host(base), board=board)
    found = [Release(str(item.get("release", "")), str(item.get("type", "")),
                     str(item.get("date") or item.get("label") or ""), bool(item.get("withdrawn")))
             for item in listed if isinstance(item, dict) and item.get("release")]
    return sorted(found, key=_when, reverse=True)  # the sort keeps the service's order for equal dates


def target(env: Env, family: Family, board: str) -> Target:
    """The service's own description of a board, and the other versions of it that exist."""
    listed = _json(env, service(family), "/api/targets", missing=[])
    rows = [row for row in listed if isinstance(row, dict) and row.get("target")] if isinstance(listed, list) else []
    mine = next((row for row in rows if same_name(str(row["target"]), board)), None)
    if mine is None:
        return Target(board)
    maker, mcu = str(mine.get("manufacturer") or ""), str(mine.get("mcu") or "")
    related = [str(row["target"]) for row in rows
               if same_name(str(row.get("manufacturer") or ""), maker) and same_name(str(row.get("mcu") or ""), mcu)]
    return Target(str(mine["target"]), maker, mcu, str(mine.get("group") or ""), tuple(variants(board, related)))


def selectable(env: Env, family: Family, release: str) -> set[str]:
    """Every feature that can be chosen for a release."""
    answer = _json(env, service(family), f"/api/options/{quote(release, safe='')}", missing={})
    groups = answer.values() if isinstance(answer, dict) else []
    return {str(item["value"]) for group in groups if isinstance(group, list)
            for item in group if isinstance(item, dict) and item.get("value")}


def pick(found: list[Release], wanted: str, board: str) -> Release:
    """The release the user means. "latest" is the newest stable one that was not withdrawn."""
    if wanted.strip().lower() == LATEST:
        for release in found:
            if release.stable and not release.withdrawn:
                return release
        wanted = "a stable release"
    for release in found:
        if release.name == wanted.strip():
            if release.withdrawn:
                raise UserError("E_RELEASE_WITHDRAWN", release=release.name)
            return release
    raise UserError("E_RELEASE_UNKNOWN", release=wanted, board=board,
                    available=", ".join(release.name for release in found) or "none")


def _options(items: object) -> tuple[str, ...]:
    if not isinstance(items, list):
        return ()
    return tuple(dict.fromkeys(str(item) for item in items if isinstance(item, str) and item.strip()))


def built_with(env: Env, family: Family, build_key: str) -> tuple[str, ...]:
    """The features a build was requested with, by the key the firmware reports. Empty when
    the service no longer knows the build (or it was made somewhere else)."""
    if not build_key:
        return ()
    answer = _json(env, service(family), f"/api/builds/{quote(build_key, safe='')}/json", missing={})
    request = answer.get("request") if isinstance(answer, dict) else None
    return _options(request.get("options")) if isinstance(request, dict) else ()


def default_options(env: Env, family: Family, release: str) -> tuple[str, ...]:
    """The features the service itself preselects for a release."""
    answer = _json(env, service(family), f"/api/options/{quote(release, safe='')}", missing={})
    chosen = [_CLOUD_BUILD]
    if isinstance(answer, dict):
        for group in answer.values():
            if isinstance(group, list):
                chosen += [item.get("value") for item in group
                           if isinstance(item, dict) and item.get("default") and item.get("value")]
    return _options(chosen)


def _file_name(offered: object, family: Family, board: str, release: str, key: str) -> str:
    name = Path(str(offered or "")).name
    if _SAFE_NAME.match(name):
        return name
    clean = re.sub(r"[^A-Za-z0-9._-]", "_", f"{family.name.lower()}_{release}_{board}_{key[:8]}")
    return f"{clean}.hex"


def _store(data: bytes, directory: Path, name: str) -> tuple[Path, bool]:
    """Write the file in one step, so a stopped download never leaves half a firmware file."""
    final = directory / name
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if final.is_file() and final.read_bytes() == data:
            return final, True
        fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, final)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise UserError("E_DISK", path=directory,
                        detail=f"The firmware file cannot be saved: {exc.strerror or exc}.") from None
    return final, False


def fetch(env: Env, family: Family, board: str, release: str, options: tuple[str, ...],
          options_source: str, on_status: Status | None = None) -> Download:
    """Have the service build `release` for `board` with `options`, and save the file.

    The service hands out a build it already made at once, so asking again costs nothing.
    """
    base, host = service(family), _host(service(family))
    say = on_status or (lambda text: None)
    say(f"Asking {host} for {family.name} {release} for {board}…")
    asked = _json(env, base, "/api/builds", {"target": board, "release": release, "options": list(options)})
    if not isinstance(asked, dict) or not re.fullmatch(r"[0-9A-Za-z-]{8,64}", str(asked.get("key", ""))):
        problems = asked.get("validationErrors") if isinstance(asked, dict) else None
        raise UserError("E_SERVICE", host=host,
                        detail=f"It did not accept the request: {problems}." if problems
                        else "It did not say which build it started.")
    key = str(asked["key"])
    log_url = f"{base}/api/builds/{key}/log"

    deadline = time.monotonic() + env.settings.build_timeout
    started = time.monotonic()
    while True:
        state = _json(env, base, f"/api/builds/{key}/status")
        status = str(state.get("status", "")).lower() if isinstance(state, dict) else ""
        if status == "success":
            break
        if status not in _WAITING:
            raise UserError("E_BUILD_FAILED", release=release, board=board, detail=status or "no status", log=log_url)
        if time.monotonic() >= deadline:
            raise UserError("E_BUILD_TIMEOUT", timeout=int(env.settings.build_timeout))
        say(f"{host} is building the firmware… ({int(time.monotonic() - started)} s, usually under a minute)")
        env.sleep(_POLL_SECONDS)

    say(f"Downloading from {host}…")
    path = str(asked.get("url") or f"/api/builds/{key}/hex")
    if not path.startswith("/") or path.startswith("//"):
        raise UserError("E_SERVICE", host=host, detail="It pointed to a download somewhere else.")
    code, data = _get(env, base, path)
    if code != 200 or not data:
        raise UserError("E_SERVICE", host=host, detail=f"The download ended with HTTP status {code}.")
    digest = sha256_bytes(data)
    promised = str(state.get("hash", "")) if isinstance(state, dict) else ""
    verified = promised.startswith("sha256_")
    if verified and promised[7:].lower() != digest:
        raise UserError("E_DOWNLOAD_CORRUPT", detail=f"The file's checksum is {digest[:16]}…, "
                                                    f"the service's is {promised[7:23]}….")
    saved, reused = _store(data, env.settings.firmware_dir, _file_name(asked.get("file"), family, board, release, key))
    log.info("firmware %s saved to %s (sha256 %s, options %s from %s)", key, saved, digest, options, options_source)
    return Download(saved, board, release, tuple(options), options_source, digest, key, reused, verified)
