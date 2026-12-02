"""What fpv-flasher remembers between runs: the last flash, the history, known devices."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from .config import Settings

log = logging.getLogger(__name__)


SCHEMA = 1


def _record_path(settings: Settings) -> Path:
    return settings.state_dir / "last_flash.json"


def _write_whole(path: Path, text: str) -> None:
    """Replace a file in one step, so a crash never leaves half of it."""
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


def _append_history(settings: Settings, record: dict) -> None:
    with history_path(settings).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"schema": SCHEMA, **record}) + "\n")


def save_record(settings: Settings, record: dict) -> None:
    """Remember the state of the current flash. A finished flash is also added to the history.

    A flash that began and never recorded a result (the program was killed) would vanish when
    the next one starts, so it is moved into the history as "UNFINISHED" first.
    """
    try:
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        if record.get("status") == "started":
            previous = load_record(settings)
            if previous and previous.get("status") == "started":
                _append_history(settings, {**previous, "status": "UNFINISHED"})
        _write_whole(_record_path(settings), json.dumps(record, indent=2) + "\n")
        if record.get("status") != "started":
            _append_history(settings, record)
    except OSError:
        log.exception("could not save the flash record")


def load_record(settings: Settings) -> dict | None:
    try:
        record = json.loads(_record_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _same_device(record: dict, usb_serial: str, port_path: str) -> bool:
    """Was this record made for that flight controller? By USB serial when both are known
    (a flash begun in DFU mode has none), otherwise by the USB port it was plugged into."""
    recorded = record.get("usb_serial") or ""
    if recorded and usb_serial:
        return recorded == usb_serial
    return bool(port_path) and record.get("port_path") == port_path


def last_for_device(settings: Settings, usb_serial: str, port_path: str) -> dict | None:
    """The most recent flash recorded for this flight controller, finished or not."""
    latest = load_record(settings)
    for record in ([latest] if latest else []) + load_history(settings)[::-1]:
        if _same_device(record, usb_serial, port_path):
            return record
    return None


def new_record(*, port_path: str, image_sha256: str, file: str, board_before: str, expected_version: str,
               firmware_before: str, usb_serial: str, dfu_serial: str, blocks: list[dict], full_erase: bool,
               readback: bool, backup: str, tool_version: str) -> dict:
    """What is known about a flash before its first write."""
    return dict(port_path=port_path, image_sha256=image_sha256, file=file, board_before=board_before,
                expected_version=expected_version, firmware_before=firmware_before, usb_serial=usb_serial,
                dfu_serial=dfu_serial, blocks=blocks, full_erase=full_erase, readback=readback,
                backup=backup, tool_version=tool_version)


def history_path(settings: Settings) -> Path:
    return settings.state_dir / "history.jsonl"


def load_history(settings: Settings) -> list[dict]:
    """Finished flashes, oldest first. Lines that cannot be read are skipped."""
    entries: list[dict] = []
    try:
        lines = history_path(settings).read_text(encoding="utf-8").splitlines()
    except OSError:
        return entries
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _devices_path(settings: Settings) -> Path:
    return settings.state_dir / "known_devices.json"


def _load_devices(settings: Settings) -> dict:
    try:
        data = json.loads(_devices_path(settings).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def remembered_dfu_serial(settings: Settings, normal_serial: str) -> str | None:
    """The DFU-mode serial this flight controller showed at an earlier, verified flash."""
    entry = _load_devices(settings).get(normal_serial) if normal_serial else None
    return entry.get("dfu_serial") if isinstance(entry, dict) else None


def remember_device(settings: Settings, normal_serial: str, dfu_serial: str, board: str) -> None:
    """A flight controller reports a different USB identity in DFU mode and nothing in that
    mode says which board it is. Once a flash has been verified, the pair is remembered so a
    different device on the same USB port can be noticed next time."""
    if not normal_serial or not dfu_serial:
        return
    devices = _load_devices(settings)
    devices[normal_serial] = {"dfu_serial": dfu_serial, "board": board}
    try:
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        _write_whole(_devices_path(settings), json.dumps(devices, indent=2) + "\n")
    except OSError:
        log.exception("could not save the known devices")


def board_of_dfu_serial(settings: Settings, dfu_serial: str) -> str:
    """The board a device in DFU mode was at an earlier, verified flash; empty when not known."""
    if not dfu_serial:
        return ""
    for entry in _load_devices(settings).values():
        if isinstance(entry, dict) and entry.get("dfu_serial") == dfu_serial:
            return str(entry.get("board", ""))
    return ""
