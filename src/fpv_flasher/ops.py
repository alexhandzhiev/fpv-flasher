"""What fpv-flasher can do besides flashing, for any front end.

Each function does the work and returns plain data. Nothing here prints or asks: the
command line (or another front end) decides how to show the result.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from typing import Callable, Iterator

from pathlib import Path

from . import backup as backup_mod
from . import restore as restore_mod
from . import catalog, suit, system
from .classify import Outcome, version_matches
from .devices import DFU, NORMAL, Candidate, Choose, Env, scan, select
from .families import Family, families_with_builds
from .messages import Rendered, UserError, render
from .profiles import Profile, find_profile
from .firmware import load_firmware
from .records import board_of_dfu_serial, last_for_device, load_history, load_record

log = logging.getLogger(__name__)


# --- devices -----------------------------------------------------------------
@dataclass
class DeviceView:
    candidate: Candidate
    profile: Profile | None = None
    dfu_access: bool | None = None  # in DFU mode: may this user open it? None in normal mode


def list_devices(env: Env, port_path: str | None = None) -> list[DeviceView]:
    """Everything connected that could be a flight controller, with what is known about each."""
    views = []
    for cand in scan(env, port_path):
        profile = find_profile(cand.identity.board, env.settings.profile_dir) if cand.identity else None
        access = env.can_open_usb(cand.usb) if cand.mode == DFU and cand.usb else None
        views.append(DeviceView(cand, profile, access))
    return views


@dataclass(frozen=True)
class PortView:
    """A connected device as the system lists it. Nothing was opened to learn this."""

    mode: str         # "DFU", or "SERIAL": a USB serial port that may or may not be a flight controller
    port_path: str
    usb_id: str
    serial: str
    label: str
    device: str       # the serial port's name; empty in DFU mode
    accessible: bool  # may this user open it?


def list_ports(env: Env) -> list[PortView]:
    """What is plugged in, without opening anything.

    Safe to call again and again: unlike list_devices, it sends nothing to any device, so it
    cannot disturb one. It therefore cannot tell a flight controller from another serial
    device; list_devices(env, port_path) asks one port.
    """
    ports = [PortView(DFU, dev.port_path, dev.usb_id, dev.serial, dev.label, "", env.can_open_usb(dev))
             for dev in env.list_usb() if dev.is_dfu]
    ports += [PortView("SERIAL", port.port_path or port.device, f"{port.vid or '?'}:{port.pid or '?'}",
                       port.serial, port.description or port.device, port.device, port.accessible)
              for port in env.list_serial()]
    return sorted(ports, key=lambda port: (port.port_path, port.mode))


@dataclass(frozen=True)
class PortChange:
    added: tuple[PortView, ...]
    removed: tuple[PortView, ...]
    ports: tuple[PortView, ...]  # everything connected after the change


def watch_ports(env: Env, stop: Callable[[], bool], interval: float = 1.0,
                initial: bool = True) -> Iterator[PortChange]:
    """Yield a change each time a device is plugged in, unplugged, or switches mode.

    Looks at what the system lists every `interval` seconds until stop() is true. With
    `initial`, the first change reports everything already connected.
    """
    known: tuple[PortView, ...] | None = None
    while not stop():
        try:
            now = tuple(list_ports(env))
        except OSError:  # the device list changes under us while something is plugged in
            log.info("could not list devices; trying again", exc_info=True)
            now = known or ()
        if known is None:
            if initial:
                yield PortChange(now, (), now)
        elif now != known:
            yield PortChange(tuple(p for p in now if p not in known),
                             tuple(p for p in known if p not in now), now)
        known = now
        if stop():
            break
        env.sleep(interval)


# --- backup ------------------------------------------------------------------
def take_backup(env: Env, port_path: str | None, with_dump: bool, choose: Choose) -> backup_mod.Backup:
    """Save one flight controller's settings. Leaving its command line restarts it."""
    settings = env.settings
    system.check_workdirs(settings)
    lock = system.FlashLock(settings)
    lock.acquire()  # a backup uses the same serial port a flash would
    try:
        chosen = select(scan(env, port_path), port_path, choose)
        if chosen.mode == DFU:
            raise UserError("E_BACKUP_IN_DFU")
        with backup_mod.open_session(env.transport(chosen.serial.device),
                                     settings.cli_timeout, settings.cli_idle) as session:
            return backup_mod.take(session, chosen.identity, with_dump, settings.backup_dir,
                                   chosen.port_path, chosen.usb.serial if chosen.usb else "")
    finally:
        lock.release()


# --- restore -----------------------------------------------------------------
def saved_backups(env: Env, board: str | None = None) -> list[restore_mod.SavedBackup]:
    """Backups on this computer, newest first; for one board when it is named."""
    return restore_mod.list_backups(env.settings.backup_dir, board)


def restore_settings(env: Env, port_path: str | None, choose: Choose, backup_dir: Path | None,
                     pick: Callable[[list[restore_mod.SavedBackup]], "restore_mod.SavedBackup | None"],
                     confirm: Callable[[restore_mod.Preview], bool],
                     keep_rest: Callable[[list[restore_mod.Rejected]], bool],
                     progress: Callable[[int, int], None] = lambda done, total: None,
                     status: Callable[[str], None] = lambda text: None) -> restore_mod.Result:
    """Put a backup's settings back on one flight controller.

    Without `backup_dir`, `pick` chooses among the backups made from the same board, newest
    first. `confirm` sees what would change before anything is sent; `keep_rest` is asked
    when the flight controller did not accept some lines. Nothing is stored unless both
    agree, and the settings as they were are saved to a new backup first.
    """
    settings = env.settings
    system.check_workdirs(settings)
    lock = system.FlashLock(settings)
    lock.acquire()  # the same serial port a flash would use
    try:
        chosen = select(scan(env, port_path), port_path, choose)
        if chosen.mode == DFU:
            raise UserError("E_RESTORE_IN_DFU")
        if backup_dir is not None:
            saved = restore_mod.read_backup(backup_dir)
            if saved is None:
                raise UserError("E_RESTORE_BACKUP_UNUSABLE", backup=backup_dir,
                                detail="it has no readable metadata.json, so it is not a backup made by fpv-flasher")
        else:
            board = chosen.identity.board
            offered = saved_backups(env, board)
            if not offered:
                raise UserError("E_NO_BACKUP", board=board, folder=settings.backup_dir)
            saved = pick(offered)
            if saved is None:
                return restore_mod.Result(restore_mod.CANCELLED)
        return restore_mod.run(env, chosen, saved, confirm, keep_rest, progress, status)
    finally:
        lock.release()


def default_backup(offered: list[restore_mod.SavedBackup]) -> restore_mod.SavedBackup:
    """The newest backup that is not the copy an earlier restore saved; else the newest."""
    return next((saved for saved in offered if not saved.before_restore), offered[0])


# --- rescue ------------------------------------------------------------------
@dataclass(frozen=True)
class RescueOffer:
    """What this computer knows about a flight controller that only shows up in DFU mode."""

    file: Path | None = None   # firmware that was verified running on this very one, still on this computer
    version: str = ""
    flashed: str = ""          # when that was
    board: str = ""            # the board it was then; empty when this computer never flashed it


def _recorded_file(env: Env, record: dict) -> Path | None:
    """The firmware file of a recorded flash, by its checksum: where it was, or in the firmware folder."""
    digest = record.get("image_sha256") or ""
    places = [Path(str(record.get("file") or ""))]
    try:
        places += sorted(path for path in env.settings.firmware_dir.iterdir() if path.is_file())
    except OSError:
        pass
    for path in places:
        try:
            # The record holds the checksum of what the file writes, not of the file's bytes.
            if digest and path.is_file() and load_firmware(path).image_sha256 == digest:
                return path
        except (OSError, UserError):
            continue
    return None


def rescue_offer(env: Env, dfu_serial: str) -> RescueOffer:
    """The last firmware proven to run on the flight controller with this DFU-mode serial.

    Only a flash that ended with the new firmware verified counts, and only for the same
    device: the USB port says nothing about which flight controller is plugged into it.
    """
    board = board_of_dfu_serial(env.settings, dfu_serial)
    if dfu_serial:
        for record in load_history(env.settings)[::-1]:
            if record.get("dfu_serial") == dfu_serial and record.get("status") == Outcome.FLASH_SUCCESS.value:
                file = _recorded_file(env, record)
                if file is not None:
                    return RescueOffer(file, str(record.get("expected_version") or ""), str(record.get("time") or ""),
                                       str(record.get("board_after") or record.get("board_before") or board))
    return RescueOffer(board=board)


def rescue_scan(env: Env) -> tuple[list[Candidate], list[Candidate]]:
    """(devices in DFU mode, flight controllers that answer normally), right now."""
    found = scan(env)
    return ([candidate for candidate in found if candidate.mode == DFU],
            [candidate for candidate in found if candidate.mode == NORMAL and candidate.identity is not None])


# --- firmware from a build service -------------------------------------------
@dataclass
class FirmwareOffer:
    """What can be put on a board, and what would be asked for."""

    board: str
    family: str
    installed: str                        # the version running now; empty when no device was asked
    releases: list[catalog.Release]
    options: tuple[str, ...]              # features a download would be built with
    options_source: str                   # catalog.FROM_DEVICE, FROM_DEFAULTS or FROM_USER
    port_path: str = ""
    notes: list[Rendered] = field(default_factory=list)  # what was noticed about the board itself


@dataclass
class _Subject:
    family: Family
    board: str
    installed: str = ""
    build_key: str = ""
    port_path: str = ""
    manufacturer: str = ""  # as the flight controller reports them; empty when it was not asked
    mcu: str = ""


def _subject(env: Env, port_path: str | None, choose: Choose, board: str | None) -> _Subject:
    """Which board firmware is wanted for: the one named, or else the one connected."""
    if board:
        families = families_with_builds()
        if len(families) != 1:
            raise UserError("E_NO_FIRMWARE_SOURCE", firmware="this")
        return _Subject(families[0], board.strip())
    chosen = select(scan(env, port_path), port_path, choose)
    if chosen.identity is None:
        raise UserError("E_BOARD_NEEDED", detail="The flight controller is in DFU mode, where it cannot say "
                                                 "which board it is.")
    ident = chosen.identity
    if not ident.board:
        raise UserError("E_BOARD_NEEDED", detail="The flight controller did not report a board name.")
    return _Subject(ident.family, ident.board, ident.version, ident.build_key, chosen.port_path,
                    ident.manufacturer, ident.target_name)


def _board_notes(env: Env, subject: _Subject) -> list[Rendered]:
    """Does the service mean the same board the flight controller is? And are there others like it?"""
    known = catalog.target(env, subject.family, subject.board)
    notes: list[Rendered] = []
    differs = [f"{what}: the flight controller reports {mine}, the build service lists {theirs}"
               for what, mine, theirs in (("manufacturer", subject.manufacturer, known.manufacturer),
                                          ("processor", subject.mcu, known.mcu))
               if mine and theirs and not suit.same_name(mine, theirs)]
    if differs:
        text = "; ".join(differs)
        notes.append(render("W_TARGET_DIFFERS", board=subject.board, detail=text[:1].upper() + text[1:] + "."))
    if known.relatives:
        notes.append(render("I_BOARD_VARIANTS", board=subject.board, variants=", ".join(known.relatives)))
    return notes


def _release_notes(env: Env, subject: _Subject, release: catalog.Release, options: tuple[str, ...],
                   source: str, board_named: bool) -> list[Rendered]:
    """What is worth knowing about putting this release, with these features, on this board."""
    notes: list[Rendered] = []
    if not release.stable:
        notes.append(render("W_UNSTABLE_RELEASE", release=release.name, kind=release.kind or "not stable"))
    if subject.installed and source == catalog.FROM_DEVICE and not suit.same_name(subject.installed, release.name):
        # Only what could be chosen for the installed release counts as a feature; the rest of
        # a build's list is the service's own bookkeeping.
        had = set(options) & catalog.selectable(env, subject.family, subject.installed)
        gone = sorted(had - catalog.selectable(env, subject.family, release.name)) if had else []
        if gone:
            notes.append(render("W_FEATURE_MISSING", release=release.name, features=", ".join(gone)))
    warning = options_warning(source, board_named)
    if warning:
        notes.append(warning)
    return notes


def _build_options(env: Env, subject: _Subject, release: str, given: tuple[str, ...]) -> tuple[tuple[str, ...], str]:
    if given:
        return given, catalog.FROM_USER
    reported = catalog.built_with(env, subject.family, subject.build_key)
    if reported:
        return reported, catalog.FROM_DEVICE
    return catalog.default_options(env, subject.family, release), catalog.FROM_DEFAULTS


def firmware_offer(env: Env, port_path: str | None, choose: Choose, board: str | None = None,
                   options: tuple[str, ...] = ()) -> FirmwareOffer:
    """The releases for the connected (or named) board. Asks the flight controller what it is;
    changes nothing on it."""
    subject = _subject(env, port_path, choose, board)
    found = catalog.releases(env, subject.family, subject.board)
    newest = next((r.name for r in found if r.stable and not r.withdrawn), found[0].name)
    chosen, source = _build_options(env, subject, newest, options)
    return FirmwareOffer(subject.board, subject.family.name, subject.installed, found, chosen, source,
                         subject.port_path, _board_notes(env, subject) + _options_notes(source, bool(board)))


def download_firmware(env: Env, port_path: str | None, choose: Choose, release: str = catalog.LATEST,
                      board: str | None = None, options: tuple[str, ...] = (),
                      on_status: catalog.Status | None = None) -> catalog.Download:
    """Get one release for the connected (or named) board and save it. Changes nothing on the
    flight controller."""
    system.check_workdirs(env.settings)
    subject = _subject(env, port_path, choose, board)
    wanted = catalog.pick(catalog.releases(env, subject.family, subject.board), release, subject.board)
    chosen, source = _build_options(env, subject, wanted.name, options)
    notes = _board_notes(env, subject) + _release_notes(env, subject, wanted, chosen, source, bool(board))
    version = suit.version_note(subject.installed, wanted.name)
    got = catalog.fetch(env, subject.family, subject.board, wanted.name, chosen, source, on_status)
    return replace(got, port_path=subject.port_path, notes=tuple(notes + ([version] if version else [])))


def _options_notes(source: str, board_named: bool) -> list[Rendered]:
    warning = options_warning(source, board_named)
    return [warning] if warning else []


def options_warning(source: str, board_named: bool) -> Rendered | None:
    """What to tell the user when the features were not taken from their flight controller."""
    if source != catalog.FROM_DEFAULTS:
        return None
    return render("W_DEFAULT_OPTIONS", detail="The board was named with --board, so no flight controller was asked."
                  if board_named else "The flight controller does not report which features it was built with, "
                                      "or the build service no longer knows that build.")


# --- verify ------------------------------------------------------------------
@dataclass
class VerifyReport:
    candidate: Candidate
    record: dict | None = None      # the last flash recorded for this flight controller
    expected_version: str = ""      # the version that flash's file name gave, if any
    version_ok: bool | None = None  # None: nothing to compare
    messages: list[Rendered] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """False when the flight controller is not running what the last flash should have left."""
        return self.candidate.mode == NORMAL and self.version_ok is not False


def verify(env: Env, port_path: str | None, choose: Choose) -> VerifyReport:
    """What the flight controller reports now, against the last flash recorded for it."""
    chosen = select(scan(env, port_path), port_path, choose)
    report = VerifyReport(chosen)
    if chosen.mode == DFU:
        report.messages.append(render("W_STAYS_DFU"))
        return report
    ident = chosen.identity
    usb_serial = chosen.usb.serial if chosen.usb and chosen.usb.serial else (chosen.serial.serial or "")
    record = report.record = last_for_device(env.settings, usb_serial, chosen.port_path)
    if record is None:
        nothing_at_all = load_record(env.settings) is None and not load_history(env.settings)
        report.messages.append(render("I_NO_LAST_FLASH" if nothing_at_all else "I_NO_RECORD_FOR_DEVICE"))
        return report
    if record.get("status") in ("started", "UNFINISHED"):
        report.messages.append(render("W_LAST_FLASH_UNFINISHED"))
    expected = report.expected_version = record.get("expected_version") or ""
    if expected:
        report.version_ok = version_matches(expected, ident.version)
        if not report.version_ok:
            report.messages.append(render("W_VERSION_MISMATCH", reported=ident.firmware,
                                          expected=f"version {expected}"))
    before = record.get("board_before") or ""
    if before and before != ident.board:
        report.messages.append(render("W_BOARD_CHANGED", reported=ident.board, expected=before))
    return report


# --- history -----------------------------------------------------------------
def history(env: Env, limit: int) -> list[dict]:
    """The most recent finished flashes, oldest first."""
    return load_history(env.settings)[-max(1, limit):]


# --- permissions -------------------------------------------------------------
@dataclass
class AccessRow:
    kind: str        # "dfu", "flight controller" or "other serial"
    label: str
    port_path: str
    usb_id: str
    accessible: bool
    note: str = ""


@dataclass
class AccessReport:
    rows: list[AccessRow]
    groups: list[str]
    modemmanager: bool
    missing_rules: list[str]  # udev rules that would give access and are not installed yet
    rule_file: str


def access_report(env: Env) -> AccessReport:
    """Who may open the connected devices, and the udev rules that would fix it."""
    dfu_devices = [dev for dev in env.list_usb() if dev.is_dfu]
    ports = env.list_serial()
    if not dfu_devices and not ports:
        raise UserError("E_NO_DEVICE")
    # Rules are only offered for serial ports that answered as a flight controller: a modem or
    # an adapter that happens to be plugged in must not have its access changed.
    answered = {c.serial.device for c in scan(env) if c.mode == NORMAL and c.identity and c.serial}
    rows: list[AccessRow] = []
    rules: list[str] = []
    for dev in dfu_devices:
        rows.append(AccessRow("dfu", dev.label, dev.port_path, dev.usb_id, env.can_open_usb(dev)))
        rules.append(system.udev_rule_for_dfu(dev))
    for port in ports:
        group = system.device_group(port.device)
        note = "" if port.accessible or not group else f"members of group '{group}' can open it"
        is_fc = port.device in answered
        rows.append(AccessRow("flight controller" if is_fc else "other serial",
                              f"{port.description or port.device} ({port.device})", port.port_path or "",
                              f"{port.vid or '?'}:{port.pid or '?'}", port.accessible, note))
        if port.pid and is_fc:
            rules.append(system.udev_rule_for_serial(port))
    current = system.existing_rules()
    missing = list(dict.fromkeys(rule for rule in rules if rule not in current))
    return AccessReport(rows, system.user_groups(), system.modemmanager_running(), missing,
                        str(system.UDEV_RULE_FILE))


def install_rules(env: Env, rules: list[str]) -> None:
    """Install udev rules with administrator rights. The caller must have asked the user."""
    if not system.install_udev_rules(rules, run=env.run_privileged):
        raise UserError("E_SUDO")


# --- first-time setup of this computer -------------------------------------------
OK, TODO, RELOGIN, LATER, CANNOT = "ok", "todo", "relogin", "later", "cannot"


@dataclass
class SetupItem:
    key: str      # "tool", "serial_group", "dfu_rule", "device_rules"
    title: str
    state: str    # OK, TODO (setup can do it), RELOGIN (done; log out and in), LATER (cannot be
                  # told yet), CANNOT (do it by hand)
    detail: str
    commands: list[list[str]] = field(default_factory=list)  # run as administrator, shown first
    rules: list[str] = field(default_factory=list)           # udev rules to add


@dataclass
class SetupReport:
    items: list[SetupItem]

    @property
    def todo(self) -> list[SetupItem]:
        return [item for item in self.items if item.state == TODO]

    @property
    def relogin(self) -> bool:
        return any(item.state == RELOGIN for item in self.items)


def setup_report(env: Env) -> SetupReport:
    """What this computer needs before it can flash, worked out from the computer itself:
    its package tool, the group its serial ports belong to, and the devices connected now."""
    settings, items = env.settings, []
    try:
        binary = system.find_dfu_util(settings)
        items.append(SetupItem("tool", "Flashing tool (dfu-util)", OK,
                               f"{binary}: {system.dfu_util_version(binary)}"))
    except UserError as exc:
        command = system.package_install_command("dfu-util")
        if command and exc.code == "E_DFU_UTIL_MISSING":
            items.append(SetupItem("tool", "Flashing tool (dfu-util)", TODO, "not installed", [command]))
        else:
            items.append(SetupItem("tool", "Flashing tool (dfu-util)", CANNOT,
                                   f"{exc.rendered.what} Install dfu-util with your distribution's package tool."))

    ports = env.list_serial()
    group, user = system.serial_group([port.device for port in ports]), system.user_name()
    title = "Access to the flight controller in normal mode (serial port)"
    if not ports:
        items.append(SetupItem("serial_group", title, LATER, "no serial port to look at: plug the flight "
                               "controller in (not in DFU mode) and run `fpv-flasher setup` again"))
    elif not group:
        items.append(SetupItem("serial_group", title, OK, "serial ports need no group here"))
    elif group in system.user_groups():
        items.append(SetupItem("serial_group", title, OK, f"you are in the group '{group}'"))
    elif system.listed_in_group(group, user):
        items.append(SetupItem("serial_group", title, RELOGIN,
                               f"you were added to the group '{group}': log out and in again for it to count"))
    else:
        items.append(SetupItem("serial_group", title, TODO, f"add {user} to the group '{group}'",
                               [["usermod", "-aG", group, user]]))

    current = system.existing_rules()
    title = "Access to the flight controller in DFU mode"
    if system.DFU_CLASS_RULE in current:
        items.append(SetupItem("dfu_rule", title, OK, "a rule covers every device in DFU mode"))
    else:
        items.append(SetupItem("dfu_rule", title, TODO, "add a rule for devices in DFU mode, whatever their make",
                               rules=[system.DFU_CLASS_RULE]))

    # A rule for each flight controller connected now: access without the group, and it keeps
    # ModemManager from probing it. Only for ports that answered as a flight controller.
    try:
        answered = [c.serial for c in scan(env) if c.mode == NORMAL and c.identity and c.serial and c.serial.pid]
    except UserError:
        answered = []
    wanted = list(dict.fromkeys(system.udev_rule_for_serial(port) for port in answered))
    missing = [rule for rule in wanted if rule not in current]
    if missing:
        items.append(SetupItem("device_rules", "The flight controller connected now", TODO,
                               "add a rule for it" + (", which also keeps ModemManager away from it"
                                                      if system.modemmanager_running() else ""), rules=missing))
    elif wanted:
        items.append(SetupItem("device_rules", "The flight controller connected now", OK, "a rule covers it"))
    return SetupReport(items)


def apply_setup(env: Env, report: SetupReport) -> SetupReport:
    """Do everything the report lists as to do, with administrator rights, and look again.
    The caller must have shown the report and asked the user."""
    todo = report.todo
    if not todo:
        return report
    if not env.authenticate():
        raise UserError("E_SUDO")
    for item in todo:
        for command in item.commands:
            log.info("setup: %s", command)
            if not env.run_privileged(command, None):
                raise UserError("E_SETUP_FAILED", step=item.title, command=" ".join(command))
    rules = [rule for item in todo for rule in item.rules]
    if rules and not system.install_udev_rules(rules, run=env.run_privileged):
        raise UserError("E_SETUP_FAILED", step="Access rules", command=f"writing {system.UDEV_RULE_FILE}")
    return setup_report(env)
