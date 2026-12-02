"""The preflight checks: everything proven before the first byte is erased or written.

Stage A runs before the flight controller is touched, Stage B once it is in DFU mode.
Each check reports into the gate; the gate decides whether a write is allowed.
"""

from __future__ import annotations

import logging
import time
from contextlib import ExitStack
from dataclasses import dataclass, field

from . import backup as backup_mod
from . import system
from .control import Control
from .devices import DFU, NORMAL, Candidate, Env, scan, select
from .dfu import DfuAlt, DfuUtil
from .firmware import (
    MATCH_LIKELY,
    MISMATCH_LIKELY,
    FirmwareImage,
    format_size,
    load_firmware,
    match_target,
    sha256_bytes,
    sha256_file,
    store_part,
)
from .gate import Gate, Status
from .messages import GENERIC_DFU_INSTRUCTIONS, Rendered, UserError, render
from .model import FlashOptions
from .msp import CliSession, FcIdentity
from .plan import DfuTarget, FlashPlan, resolve_target
from .profiles import Profile, find_profile
from .records import remembered_dfu_serial
from .classify import is_installed_build
from .suit import version_line, version_note
from .ui import Ui

log = logging.getLogger(__name__)

_NORMAL_CHECKS = ("Serial port opens", "Flight controller identity read",
                  "Settings backup saved and re-read", "Firmware matches the board")
_ALREADY = "Already installed"
_SENSORS, _VERSION, _SOURCE = ("Sensors detected by the firmware running now", "Version change",
                               "Downloaded firmware suits this board")


def _suitability(gate: Gate, opts: FlashOptions, identity: FcIdentity, image: FirmwareImage | None) -> None:
    """Checks that say whether this firmware is a sensible choice. They warn; they never block:
    the user may have a reason, and the board's manufacturer knows more than any check here."""
    if not identity.sensors:
        gate.add("A", _SENSORS, Status.NOT_POSSIBLE, "this firmware does not report its sensors, so they "
                                                     "cannot be compared after the flash")
    elif "gyro" not in identity.detected_sensors:
        gate.add("A", _SENSORS, Status.WARN, "no gyro detected", render("W_NO_GYRO_NOW"))
    else:
        gate.add("A", _SENSORS, Status.PASS, f"{', '.join(identity.detected_sensors)}; compared again after the flash")

    new = image.name_version if image else None
    line = version_line(identity.version, new or "")
    if not line:
        gate.add("A", _VERSION, Status.NOT_POSSIBLE, "the file name does not say which version it is")
    else:
        note = version_note(identity.version, new)
        gate.add("A", _VERSION, Status.WARN if note else Status.PASS, line, note)
    if image is not None and is_installed_build(image, identity):
        gate.add("A", _ALREADY, Status.PASS, f"yes: the build key the flight controller reports "
                                             f"({identity.build_key[:8]}…) is in the file. You are asked before "
                                             f"it is flashed again", render("I_ALREADY_INSTALLED",
                                                                            firmware=identity.firmware))

    if opts.source:
        gate.add("A", _SOURCE, Status.PASS, opts.source)
        for note in opts.notices:
            gate.add("A", _SOURCE, Status.WARN if note.level == "warning" else Status.PASS, note.what, note)


@dataclass
class Prepared:
    """What Stage A established. Fields stay None where a check failed or could not run."""

    dfu: DfuUtil
    image: FirmwareImage | None = None
    chosen: Candidate | None = None
    identity: FcIdentity | None = None
    profile: Profile | None = None
    backup: backup_mod.Backup | None = None
    session: CliSession | None = None  # the open command line; closing it restarts the flight controller
    already_installed: bool = False     # the file is the build the flight controller runs now
    workdirs: object = None             # set when the work folders were found usable
    warnings: list[Rendered | str] = field(default_factory=list)

    @property
    def instructions(self) -> str:
        """How to enter DFU mode by hand on this board."""
        if self.profile and self.profile.dfu_instructions:
            return self.profile.dfu_instructions
        return GENERIC_DFU_INSTRUCTIONS

    @property
    def normal_serial(self) -> str:
        """The USB serial the flight controller shows in normal mode, when it was seen there."""
        chosen = self.chosen
        return chosen.usb.serial if chosen and chosen.mode == NORMAL and chosen.usb and chosen.usb.serial else ""


def stage_a(env: Env, opts: FlashOptions, gate: Gate, lock: system.FlashLock, ui: Ui,
            stack: ExitStack, with_backup: bool = True) -> Prepared:
    """Before the flight controller is touched. An open command-line session is registered
    on `stack`, so it is closed however the flash ends."""
    settings = env.settings
    seen: dict[str, str] = {}

    def tool() -> tuple[object, str]:
        path = system.find_dfu_util(settings)
        seen["version"] = system.dfu_util_version(path)
        return path, f"{path}: {seen['version']}"

    binary = gate.run("A", "Flashing tool (dfu-util) found and runs", tool)
    if binary and not system.dfu_util_tested(seen["version"]):
        tested = ", ".join(system.TESTED_DFU_UTIL)
        gate.add("A", "dfu-util version is one fpv-flasher was tested with", Status.WARN, seen["version"],
                 render("W_DFU_UTIL_VERSION", found=seen["version"], tested=tested))
    workdirs = gate.run("A", "Work folders writable, with free space",
                        lambda: (system.check_workdirs(settings) or True, ""))
    gate.run("A", "No other flash in progress", lambda: (lock.acquire() or True, ""), needs=(workdirs,))

    dfu = DfuUtil(binary or "", sudo=opts.sudo, list_timeout=settings.list_timeout,
                  stall_timeout=settings.stall_timeout, interrupt_window=settings.interrupt_window)
    prepared = Prepared(dfu)
    if opts.sudo:
        def authenticate() -> tuple[object, str]:
            system.check_safe_for_sudo(binary)
            if not env.authenticate():
                raise UserError("E_SUDO")
            return True, "only dfu-util runs with administrator rights"
        gate.run("A", "Administrator access (--sudo)", authenticate, needs=(binary,))

    def load() -> tuple[object, str]:
        if opts.address is not None and opts.file.suffix.lower() == ".hex":
            raise UserError("E_ADDRESS_WITH_HEX")
        image = load_firmware(opts.file)
        if image.fmt == "bin" and opts.address is not None:
            image.segments = [(opts.address, image.segments[0][1])]
        kind = (f"HEX parsed, {len(image.segments)} block(s)" if image.fmt == "hex" else "binary")
        return image, f"{image.source.name}: {kind}, {format_size(image.size)}, sha256 {image.source_sha256[:16]}…"

    image = prepared.image = gate.run("A", "Firmware file valid and prepared", load, needs=(workdirs,))

    def choose() -> tuple[object, str]:
        candidates = scan(env, opts.port_path)
        cand = select(candidates, opts.port_path, ui.choose_device)
        if cand.mode == NORMAL and not cand.serial.port_path:
            # Without the USB port it sits on, the device could not be recognised again once
            # it restarts into DFU mode.
            raise UserError("E_NO_USB_PATH", port=cand.serial.device)
        if cand.mode == DFU:
            for other in candidates:
                if other is not cand and other.problem is not None:
                    prepared.warnings.append(
                        f"Another connected device was ignored ({other.describe()}). "
                        "Make sure the device in DFU mode is the one you mean to flash.")
        return cand, cand.describe()

    chosen = prepared.chosen = gate.run("A", "Exactly one device selected", choose)
    serial_opens, identity_read, backup_saved, target_matches = _NORMAL_CHECKS

    if chosen is None:
        for name in _NORMAL_CHECKS:
            gate.add("A", name, Status.NOT_RUN, "an earlier check failed")
        return prepared
    if chosen.mode == DFU:
        for name in _NORMAL_CHECKS:
            gate.add("A", name, Status.NOT_POSSIBLE, "the flight controller is in DFU mode")
        prepared.warnings.append(render("W_DFU_NO_BACKUP"))
        return prepared

    identity = prepared.identity = chosen.identity
    profile = prepared.profile = find_profile(identity.board, settings.profile_dir)
    gate.add("A", serial_opens, Status.PASS, chosen.serial.device)
    gate.add("A", identity_read, Status.PASS, f"{identity.board}, {identity.firmware}")
    if image is None:
        gate.add("A", target_matches, Status.NOT_RUN, "an earlier check failed")
    else:
        verdict, evidence = match_target(identity.board, image)
        detail = "; ".join(evidence)
        if verdict == MATCH_LIKELY:
            gate.add("A", target_matches, Status.PASS, f"{verdict}: {detail}")
        elif verdict == MISMATCH_LIKELY and not opts.other_board:
            gate.add("A", target_matches, Status.FAIL, f"{verdict}: {detail}",
                     render("E_TARGET_MISMATCH", board=identity.board, firmware_target=image.name_target))
        elif verdict == MISMATCH_LIKELY:
            gate.add("A", target_matches, Status.WARN, f"{verdict}: {detail} (allowed with --other-board)",
                     render("W_TARGET_MISMATCH", board=identity.board, firmware_target=image.name_target))
        else:
            gate.add("A", target_matches, Status.WARN, f"{verdict}: {detail}",
                     render("W_TARGET_UNKNOWN", board=identity.board))
        if profile:
            prepared.warnings.extend(profile.warnings_for(image.name_target))
    _suitability(gate, opts, identity, image)
    prepared.already_installed = image is not None and is_installed_build(image, identity)

    prepared.workdirs = workdirs
    if with_backup:
        take_backup(env, opts, gate, prepared, stack)
    return prepared


def take_backup(env: Env, opts: FlashOptions, gate: Gate, prepared: Prepared, stack: ExitStack) -> None:
    """The last check before DFU mode: save the settings. It leaves the command line open (the
    restart into DFU mode is asked for there), so it is only done once every other check has
    passed. Only for a flight controller that Stage A found running normally."""
    settings, chosen, identity = env.settings, prepared.chosen, prepared.identity
    backup_saved = _NORMAL_CHECKS[2]
    if gate.failed:
        gate.add("A", backup_saved, Status.NOT_RUN, "an earlier check failed")
    elif opts.dry_run:
        gate.add("A", backup_saved, Status.NOT_RUN, "dry run: taking a backup restarts the flight controller")
    else:
        def save() -> tuple[object, str]:
            session = backup_mod.open_session(env.transport(chosen.serial.device),
                                              settings.cli_timeout, settings.cli_idle)
            stack.callback(session.close)
            prepared.session = session
            saved = backup_mod.take(session, identity, opts.with_dump, settings.backup_dir,
                                    chosen.port_path, chosen.usb.serial if chosen.usb else "")
            return saved, str(saved.directory)

        prepared.backup = gate.run("A", backup_saved, save, needs=(prepared.workdirs,))


def stage_b(env: Env, gate: Gate, dfu: DfuUtil, port_path: str, image: FirmwareImage | None,
            sudo: bool, control: Control | None = None) -> DfuTarget | None:
    """In DFU mode, before the first write."""
    def one_device() -> tuple[object, str]:
        devices = [d for d in env.list_usb() if d.is_dfu and d.port_path == port_path]
        if len(devices) != 1:
            raise UserError("E_DFU_GONE", port_path=port_path)
        return devices[0], f"USB port {port_path}, [{devices[0].usb_id}]"

    usb_dev = gate.run("B", "One DFU device on the expected USB port", one_device)

    def attempt() -> list[DfuAlt]:
        if not sudo and not env.can_open_usb(usb_dev):
            raise UserError("E_NO_ACCESS_DFU")
        listing = dfu.list_devices()
        alts = [a for a in listing.alts if a.path == port_path and a.kind == "DFU"]
        if alts:
            return alts
        if sudo and "sudo:" in listing.raw:
            raise UserError("E_SUDO")
        raise UserError("E_NO_ACCESS_DFU" if listing.cannot_open else "E_DFU_GONE", port_path=port_path)

    def access() -> tuple[object, str]:
        # A device that has just appeared gets its access rules a moment later: a failure
        # only counts once it has had time to settle.
        deadline = time.monotonic() + env.settings.dfu_settle_timeout
        while True:
            try:
                return attempt(), "with sudo" if sudo else "as this user"
            except UserError:
                if time.monotonic() >= deadline:
                    raise
                if control is not None:
                    control.raise_if_stopped()
                env.sleep(0.25)

    alts = gate.run("B", "DFU device can be opened", access, needs=(usb_dev,))

    def layouts() -> tuple[object, str]:
        named = [a for a in alts if a.layout is not None]
        if not named:
            raise UserError("E_NO_LAYOUT")
        return named, ", ".join(a.layout.name for a in named)

    with_layout = gate.run("B", "Memory layout read from the device", layouts, needs=(alts,))

    def choose_alt() -> tuple[object, str]:
        target = resolve_target(with_layout, image)
        return target, f"interface {target.alt.alt} ({target.alt.layout.name}) at {target.address:#010x}"

    target = gate.run("B", "Memory area found for the firmware", choose_alt, needs=(with_layout, image))

    def fits() -> tuple[object, str]:
        if not target.alt.layout.regular():
            raise UserError("E_LAYOUT_UNUSUAL", layout=target.alt.name)
        for part in target.parts:
            span = target.alt.layout.writable_span(part.address)
            if span == 0:
                raise UserError("E_NO_ALT", address=f"{part.address:#010x}")
            if len(part.data) > span:
                raise UserError("E_NO_FIT", need=format_size(len(part.data)), have=format_size(span))
        blocks = "1 block" if len(target.parts) == 1 else f"{len(target.parts)} blocks"
        return True, f"{format_size(target.size)} in {blocks}; flash area is {format_size(target.region_size)}"

    gate.run("B", "Firmware fits in writable flash", fits, needs=(target,))

    def unchanged() -> tuple[object, str]:
        try:
            same = sha256_file(image.source) == image.source_sha256
        except OSError:
            same = False
        if not same:
            raise UserError("E_IMAGE_CHANGED", file=image.source)
        return True, f"sha256 {image.source_sha256[:16]}…"

    gate.run("B", "Firmware file unchanged since it was checked", unchanged, needs=(image,))

    def prepared() -> tuple[object, str]:
        try:
            for part in target.parts:
                part.sha256 = sha256_bytes(part.data)
                part.path = store_part(part.data, env.settings.image_dir)
                if sha256_file(part.path) != part.sha256:
                    raise UserError("E_IMAGE_CHANGED", file=part.path)
        except OSError:
            raise UserError("E_IMAGE_CHANGED", file=env.settings.image_dir) from None
        return True, f"{len(target.parts)} binary file(s) in {env.settings.image_dir}"

    gate.run("B", "Binary image stored and re-read", prepared, needs=(target,))
    return target


def known_device_check(env: Env, gate: Gate, target: DfuTarget | None, normal_serial: str) -> None:
    """A flight controller cannot say which board it is in DFU mode. If this one was flashed
    and verified before, the device now on its USB port should show the same DFU serial."""
    if target is None or not normal_serial:
        return
    known = remembered_dfu_serial(env.settings, normal_serial)
    name = "Same device as at the last verified flash"
    if known and known != target.alt.serial:
        gate.add("B", name, Status.WARN, f"DFU serial is {target.alt.serial or 'none'}, last time it was {known}",
                 render("W_DFU_SERIAL_CHANGED", now=target.alt.serial or "none", before=known))
    elif known:
        gate.add("B", name, Status.PASS, f"DFU serial {known}")


def last_look(env: Env, dfu: DfuUtil, plan: FlashPlan, port_path: str) -> None:
    """After the confirmation, before the first write: a prompt can wait a long time.

    The files dfu-util will read are still what was checked, sudo will still run without
    asking, and the device on that USB port is still the one that was checked.
    """
    for part in plan.parts:
        try:
            same = sha256_file(part.path) == part.sha256
        except OSError:
            same = False
        if not same:
            raise UserError("E_IMAGE_CHANGED", file=part.path)
    if not dfu.sudo_still_valid():
        raise UserError("E_SUDO")
    now = [d for d in env.list_usb() if d.is_dfu and d.port_path == port_path]
    if len(now) != 1 or (now[0].vid, now[0].pid, now[0].serial or "") != (plan.alt.vid, plan.alt.pid, plan.alt.serial):
        raise UserError("E_DFU_GONE", port_path=port_path)
