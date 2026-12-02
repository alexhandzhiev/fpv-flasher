"""Configuration backups: taken through the Betaflight CLI, stored and re-read from disk."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from . import __version__
from .families import BETAFLIGHT, CommandLine
from .firmware import sha256_bytes, sha256_file
from .messages import UserError
from .msp import CliSession, FcIdentity, Transport

# Fewer non-empty lines than this means the command did not really answer.
_MIN_LINES = {"diff_all.txt": 2}


@dataclass
class Backup:
    directory: Path
    files: dict[str, str]  # file name -> sha256


def open_session(transport: Transport, timeout: float, idle: float) -> CliSession:
    """Enter the flight controller's command line. The caller must close() the session.

    Whatever goes wrong on the way in (no answer, a lost connection, Ctrl-C), the port is
    released and the command line is left, so the next attempt does not find it busy.
    """
    session = CliSession(transport, timeout, idle)
    try:
        session.enter()
    except TimeoutError as exc:
        session.close()
        raise UserError("E_BACKUP_FAILED", detail=str(exc)) from None
    except BaseException:
        session.close()
        raise
    return session


def take(session: CliSession, identity: FcIdentity, with_dump: bool, root: Path, port_path: str,
         usb_serial: str) -> Backup:
    """Read the settings through an open session and store them, verified on disk."""
    outputs = collect(session, with_dump, identity.family.command_line)
    return save(root, outputs, identity, port_path, usb_serial)


def collect(session: CliSession, with_dump: bool, commands: CommandLine = BETAFLIGHT.command_line) -> dict[str, str]:
    """Run the firmware family's settings commands in an open CLI session."""
    wanted = list(commands.backup) + ([commands.dump] if with_dump and commands.dump else [])
    outputs: dict[str, str] = {}
    try:
        for file_name, command in wanted:
            outputs[file_name] = session.command(command)
    except TimeoutError as exc:
        raise UserError("E_BACKUP_FAILED", detail=str(exc)) from None
    for file_name, command in commands.backup:
        if len([ln for ln in outputs[file_name].splitlines() if ln.strip()]) < _MIN_LINES.get(file_name, 1):
            raise UserError("E_BACKUP_FAILED", detail=f"the flight controller returned nothing useful for `{command}`")
    return outputs


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name) or "unknown"


def save(root: Path, outputs: dict[str, str], identity: FcIdentity, port_path: str, usb_serial: str,
         made: str = "") -> Backup:
    """Write a backup to a new timestamped folder (never overwriting), then verify it on disk."""
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
    base = f"{stamp}_{_safe(identity.board)}"
    work: Path | None = None
    try:
        root.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=".incomplete-", dir=root))
        hashes: dict[str, str] = {}
        for name, text in outputs.items():
            data = text.encode("utf-8")
            (work / name).write_bytes(data)
            hashes[name] = sha256_bytes(data)
        metadata = {
            "created": stamp,
            "identity": asdict(identity),
            "board": identity.board,
            "usb_port_path": port_path,
            "usb_serial": usb_serial,
            "files": hashes,
            # How completeness was established, so a later restore can judge the backup.
            "capture_check": "end of each command's output confirmed by the command-line echo",
            "diff_ends_with_save": outputs.get("diff_all.txt", "").rstrip().endswith("save"),
            # Why it was taken, when that matters later: "before_restore" for the copy a restore saves first.
            "made": made,
            "tool_version": __version__,
            "os": platform.platform(),
        }
        (work / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
        directory = root / base
        counter = 1
        while True:
            try:
                directory.mkdir()  # claims the name; never overwrites an existing backup
                break
            except FileExistsError:
                counter += 1
                directory = root / f"{base}_{counter}"
        os.replace(work, directory)
        work = None
    except OSError as exc:
        raise UserError("E_BACKUP_FAILED", detail=f"could not write to {root}: {exc.strerror or exc}") from None
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)
    # Re-read from disk: a backup only counts once it is proven to be stored intact.
    for name, expected in hashes.items():
        path = directory / name
        try:
            if sha256_file(path) != expected:
                raise UserError("E_BACKUP_FAILED", detail=f"{path} did not read back as written")
        except OSError as exc:
            raise UserError("E_BACKUP_FAILED", detail=f"could not re-read {path}: {exc.strerror or exc}") from None
    return Backup(directory, hashes)
