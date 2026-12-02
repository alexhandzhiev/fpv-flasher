"""Everything a front end is shown, as plain data that can be written as JSON.

One function per kind of thing, each returning dicts, lists, strings, numbers, booleans
and None only. The field names are a contract: add fields freely, but renaming or removing
one means raising SCHEMA. Addresses are numbers; show them in hexadecimal.
"""

from __future__ import annotations

from pathlib import Path

from .backup import Backup
from .catalog import Download, Release
from .devices import Candidate
from .gate import Check
from .messages import Rendered, UserError
from .model import CHECKLIST, Advice, FlashResult
from .msp import FcIdentity
from .ops import AccessReport, DeviceView, FirmwareOffer, PortChange, PortView, VerifyReport
from .plan import PlanView
from .ui import Phase, ProgressEvent, Question

SCHEMA = 1


def _path(path: Path | None) -> str | None:
    return str(path) if path else None


def message(rendered: Rendered, level: str | None = None) -> dict:
    return {"code": rendered.code, "level": level or rendered.level,
            "what": rendered.what, "why": rendered.why, "fix": rendered.fix}


def error(exc: UserError) -> dict:
    """A problem that ended a command. `details` are the failed checks behind a refused flash."""
    return {**message(exc.rendered), "details": [message(detail) for detail in getattr(exc, "details", [])]}


def identity(ident: FcIdentity | None) -> dict | None:
    if ident is None:
        return None
    return {"board": ident.board, "firmware": ident.firmware, "family": ident.family.name,
            "variant": ident.variant, "version": ident.version, "api": ident.api,
            "board_id": ident.board_id, "target_name": ident.target_name, "board_name": ident.board_name,
            "manufacturer": ident.manufacturer, "build_date": ident.build_date,
            "git_revision": ident.git_revision,
            "build_key": ident.build_key, "build_options": list(ident.build_options),
            "sensors": list(ident.detected_sensors) if ident.sensors else None}


def candidate(cand: Candidate) -> dict:
    usb, port = cand.usb, cand.serial
    return {
        "mode": cand.mode, "port_path": cand.port_path, "usable": cand.usable,
        "description": cand.describe(),
        "usb_id": usb.usb_id if usb else f"{port.vid or '?'}:{port.pid or '?'}" if port else "",
        "usb_serial": (usb.serial if usb else port.serial if port else "") or "",
        "label": (usb.label if usb else port.description if port else "") or "",
        "serial_device": port.device if port else "",
        "identity": identity(cand.identity),
        "problem": message(cand.problem.rendered) if cand.problem else None,
    }


def device(view: DeviceView) -> dict:
    profile = view.profile
    return {**candidate(view.candidate),
            "dfu_access": view.dfu_access,
            "profile": {"board": profile.board, "name": profile.name, "notes": list(profile.notes),
                        "dfu_instructions": profile.dfu_instructions} if profile else None}


def port(view: PortView) -> dict:
    return {"mode": view.mode, "port_path": view.port_path, "usb_id": view.usb_id, "usb_serial": view.serial,
            "label": view.label, "serial_device": view.device, "accessible": view.accessible}


def port_change(change: PortChange) -> dict:
    return {"added": [port(p) for p in change.added], "removed": [port(p) for p in change.removed],
            "ports": [port(p) for p in change.ports]}


def check(item: Check) -> dict:
    return {"stage": item.stage, "name": item.name, "status": item.status.value, "detail": item.detail,
            "message": message(item.message) if item.message else None}


def plan(view: PlanView) -> dict:
    return {
        "board": view.board, "profile": view.profile, "current_firmware": view.current_firmware,
        "file": str(view.file), "file_version": view.file_version, "file_sha256": view.file_sha256,
        "port_path": view.port_path, "usb_id": view.usb_id, "dfu_serial": view.dfu_serial,
        "memory_name": view.memory_name, "interface": view.interface, "region_size": view.region_size,
        "writes": [{"address": address, "bytes": size} for address, size in view.writes],
        "address_source": view.address_source, "start_address": view.start_address,
        "erase": [{"start": start, "end": end} for start, end in view.erase],
        "erased_undefined": view.erased_undefined, "full_erase": view.full_erase, "readback": view.readback,
        "backup_dir": _path(view.backup_dir),
        "commands": [list(command) for command in view.commands],
        "warnings": [message(w, "warning") if isinstance(w, Rendered) else {"text": str(w)}
                     for w in view.warnings],
        "confirm_word": view.confirm_word,
        "rows": [{"label": label, "text": text} for label, text in view.rows()],
    }


def advice(item: Advice) -> dict:
    return {"key": item.key, "title": item.title, "text": item.text, "level": item.level}


def question(item: Question, kind: str) -> dict:
    """`kind` is "confirm" (yes or no) or "text" (the user types the answer)."""
    return {"key": item.key, "kind": kind, "text": item.text, "expects": item.expects}


def progress(event: ProgressEvent) -> dict:
    return {"stage": event.stage, "percent": event.percent, "step": event.step, "steps": event.steps,
            "label": event.label}


def phase(item: Phase) -> dict:
    return {"phase": item.value}


def flash_result(result: FlashResult) -> dict:
    outcome = result.outcome
    return {
        "outcome": outcome.value, "summary": outcome.summary, "level": outcome.level,
        "exit_code": outcome.exit_code,
        "facts": [{"key": fact.key, "state": fact.state, "label": fact.label, "text": fact.text}
                  for fact in result.facts],
        "messages": [message(item) for item in result.messages],
        "checks": [check(item) for item in result.checks],
        "identity_before": identity(result.identity_before),
        "identity_after": identity(result.identity_after),
        "backup_dir": _path(result.backup_dir),
        "checklist": list(CHECKLIST) if outcome.needs_checklist else [],
    }


def backup(saved: Backup) -> dict:
    return {"directory": str(saved.directory),
            "files": [{"name": name, "sha256": digest} for name, digest in saved.files.items()]}


def verify_report(report: VerifyReport) -> dict:
    return {"ok": report.ok, "device": candidate(report.candidate), "last_flash": report.record,
            "expected_version": report.expected_version, "version_ok": report.version_ok,
            "messages": [message(item) for item in report.messages]}


def access_report(report: AccessReport) -> dict:
    return {
        "devices": [{"kind": row.kind, "label": row.label, "port_path": row.port_path, "usb_id": row.usb_id,
                     "accessible": row.accessible, "note": row.note} for row in report.rows],
        "groups": list(report.groups), "modemmanager": report.modemmanager,
        "missing_rules": list(report.missing_rules), "rule_file": report.rule_file,
    }


def release(item: Release) -> dict:
    return {"release": item.name, "kind": item.kind, "stable": item.stable, "date": item.date,
            "withdrawn": item.withdrawn}


def firmware_offer(offer: FirmwareOffer) -> dict:
    return {"board": offer.board, "family": offer.family, "installed": offer.installed,
            "port_path": offer.port_path, "releases": [release(item) for item in offer.releases],
            "options": list(offer.options), "options_source": offer.options_source,
            "notes": [message(note) for note in offer.notes]}


def download(item: Download) -> dict:
    return {"file": str(item.path), "board": item.board, "release": item.release, "sha256": item.sha256,
            "options": list(item.options), "options_source": item.options_source, "build_key": item.key,
            "reused": item.reused, "verified": item.verified, "port_path": item.port_path,
            "notes": [message(note) for note in item.notes]}
