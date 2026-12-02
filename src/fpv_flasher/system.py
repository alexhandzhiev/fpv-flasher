"""Host checks: tools, folders, lock, permissions, udev rules and diagnostics."""

from __future__ import annotations

import fcntl
import grp
import os
import platform
import pwd
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

from . import __version__
from .config import Settings
from .detect import SerialPort, UsbDevice
from .messages import UserError

UDEV_RULE_FILE = Path("/etc/udev/rules.d/70-fpv-flasher.rules")
PROC = Path("/proc")


def find_dfu_util(settings: Settings) -> str:
    candidate = settings.dfu_util or "dfu-util"
    found = shutil.which(candidate)
    if not found:
        raise UserError("E_DFU_UTIL_MISSING")
    return found


def dfu_util_version(binary: str) -> str:
    """The version line dfu-util prints. Raises if it cannot be run: found is not enough."""
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=10,
                             stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UserError("E_DFU_UTIL_BROKEN", path=binary, detail=str(exc)) from None
    lines = (out.stdout + out.stderr).strip().splitlines()
    if out.returncode != 0 or not lines:
        raise UserError("E_DFU_UTIL_BROKEN", path=binary,
                        detail=lines[-1] if lines else f"exit status {out.returncode}, no output")
    return lines[0]


# Versions whose output wording the verdict on a flash was checked against.
TESTED_DFU_UTIL = ("0.11",)


def dfu_util_tested(version_line: str) -> bool:
    found = re.search(r"dfu-util\s+v?(\d+\.\d+)", version_line)
    return bool(found) and found.group(1) in TESTED_DFU_UTIL


def check_safe_for_sudo(binary: str) -> None:
    """With --sudo this file runs as administrator, so it must not be replaceable by anyone else."""
    path = Path(binary).resolve()
    for item in (path, *path.parents):
        try:
            info = item.stat()
        except OSError as exc:
            raise UserError("E_SUDO_UNSAFE_TOOL", path=path, detail=f"cannot be examined ({exc.strerror})") from None
        sticky_dir = item.is_dir() and info.st_mode & 0o1000
        if info.st_uid != 0:
            raise UserError("E_SUDO_UNSAFE_TOOL", path=path, detail=f"is in a place not owned by the administrator ({item})")
        if info.st_mode & 0o022 and not sticky_dir:
            raise UserError("E_SUDO_UNSAFE_TOOL", path=path, detail=f"can be changed by other users ({item})")


def check_workdirs(settings: Settings) -> None:
    """Every folder we write to must exist, be writable and have free space."""
    for directory in (settings.log_dir, settings.image_dir, settings.backup_dir):
        try:
            directory.mkdir(parents=True, exist_ok=True)
            probe = directory / ".write-test"
            probe.write_bytes(b"ok")
            probe.unlink()
        except OSError as exc:
            raise UserError("E_DISK", path=directory, detail=f"The folder cannot be written: {exc.strerror or exc}.") from None
        free = shutil.disk_usage(directory).free
        if free < settings.min_free_bytes:
            raise UserError(
                "E_DISK",
                path=directory,
                detail=f"Only {free // (1024 * 1024)} MiB are free; at least "
                f"{settings.min_free_bytes // (1024 * 1024)} MiB are needed.",
            )


class FlashLock:
    """Prevents two flashes from running at the same time."""

    def __init__(self, settings: Settings) -> None:
        self.path = settings.state_dir / "flash.lock"
        self._fh = None

    def acquire(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fh = self.path.open("w")
        except OSError as exc:
            raise UserError("E_DISK", path=self.path.parent,
                            detail=f"The lock file cannot be created: {exc.strerror or exc}.") from None
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            raise UserError("E_LOCKED", path=self.path) from None
        self._fh = fh

    def release(self) -> None:
        if self._fh:
            fcntl.flock(self._fh, fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None


def user_groups() -> list[str]:
    names = []
    for gid in os.getgroups():
        try:
            names.append(grp.getgrgid(gid).gr_name)
        except KeyError:
            names.append(str(gid))
    return sorted(names)


def device_group(path: str | Path) -> str:
    try:
        return grp.getgrgid(os.stat(path).st_gid).gr_name
    except (OSError, KeyError):
        return ""


def modemmanager_running(proc: Path = PROC) -> bool:
    try:
        entries = list(proc.iterdir())
    except OSError:
        return False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            if (entry / "comm").read_text().strip() == "ModemManager":
                return True
        except OSError:
            continue
    return False


def udev_rule_for_dfu(device: UsbDevice) -> str:
    return (
        f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="{device.vid}", ATTR{{idProduct}}=="{device.pid}", '
        f'TAG+="uaccess"'
    )


def udev_rule_for_serial(port: SerialPort) -> str:
    return (
        f'SUBSYSTEM=="tty", ATTRS{{idVendor}}=="{port.vid}", ATTRS{{idProduct}}=="{port.pid}", '
        f'TAG+="uaccess", ENV{{ID_MM_DEVICE_IGNORE}}="1"'
    )


# Any device in DFU mode, recognised by the USB standard's own marking (interface class FE,
# subclass 01: "device firmware upgrade"), not by who made it or which chip it carries.
DFU_CLASS_RULE = ('SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ENV{ID_USB_INTERFACES}=="*:fe01*", '
                  'TAG+="uaccess"')

# How this distribution installs a package, by the package tool it has.
_INSTALLERS = (
    ("apt-get", ["apt-get", "install", "-y"]),
    ("dnf", ["dnf", "install", "-y"]),
    ("pacman", ["pacman", "-S", "--noconfirm", "--needed"]),
    ("zypper", ["zypper", "--non-interactive", "install"]),
)


def package_install_command(package: str) -> list[str] | None:
    """The command that installs `package` here, or None when no known package tool is found."""
    for tool, command in _INSTALLERS:
        found = shutil.which(tool)
        if found:
            return [found, *command[1:], package]
    return None


def serial_group(devices: list[str]) -> str:
    """The group this system gives serial ports to, read from the ports it has now. Empty
    when none of them belongs to a group of its own."""
    for device in devices:
        group = device_group(device)
        if group and group != "root":
            return group
    return ""


def user_name() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return str(os.getuid())


def listed_in_group(group: str, user: str) -> bool:
    """The user is a member according to the group list, whether or not this login session
    already has the membership (that takes logging out and in)."""
    try:
        return user in grp.getgrnam(group).gr_mem
    except KeyError:
        return False


def sudo_authenticate() -> bool:
    """Ask sudo for credentials up front, on the terminal, so transfers never prompt.

    This is the command line's way. A front end without a terminal supplies its own (see Env).
    """
    try:
        return subprocess.run(["sudo", "-v"], check=False).returncode == 0
    except OSError:
        return False


def sudo_run(command: list[str], stdin: str | None = None) -> bool:
    """Run one command as administrator through sudo, on the terminal. True when it succeeded."""
    try:
        return subprocess.run(["sudo", *command], input=stdin, text=True, stdout=subprocess.DEVNULL,
                              check=False).returncode == 0
    except OSError:
        return False


def existing_rules(rule_file: Path = UDEV_RULE_FILE) -> list[str]:
    try:
        return [ln for ln in rule_file.read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    except OSError:
        return []


def install_udev_rules(rules: list[str], rule_file: Path = UDEV_RULE_FILE,
                       run: Callable[[list[str], str | None], bool] = sudo_run) -> bool:
    """Write the rule file as administrator and reload udev. The caller must have confirmed.

    `run` executes one command with administrator rights and says whether it succeeded.
    """
    merged = existing_rules(rule_file)
    for rule in rules:
        if rule not in merged:
            merged.append(rule)
    content = "# Written by fpv-flasher: access to flight controllers for the logged-in user\n" + "\n".join(merged) + "\n"
    steps = [
        (["tee", str(rule_file)], content),
        (["udevadm", "control", "--reload-rules"], None),
        (["udevadm", "trigger", "--subsystem-match=usb", "--subsystem-match=tty"], None),
    ]
    return all(run(command, stdin) for command, stdin in steps)



def diagnostics(settings: Settings) -> dict[str, str]:
    info: dict[str, str] = {
        "fpv-flasher": __version__,
        "OS": platform.platform(),
        "Kernel": platform.release(),
        "Python": sys.version.split()[0],
        "User groups": ", ".join(user_groups()),
        "ModemManager running": "yes" if modemmanager_running() else "no",
        "udev rule file": f"{UDEV_RULE_FILE} ({'present' if UDEV_RULE_FILE.is_file() else 'not present'})",
        "Config folder": str(settings.config_dir),
        "Backup folder": str(settings.backup_dir),
        "Cache folder": str(settings.image_dir),
        "Log folder": str(settings.log_dir),
    }
    try:
        binary = find_dfu_util(settings)
        info["dfu-util"] = f"{binary} ({dfu_util_version(binary)})"
    except UserError as exc:
        info["dfu-util"] = exc.rendered.what
    for label, directory in (("Free space (backups)", settings.backup_dir), ("Free space (cache)", settings.cache_dir)):
        probe = directory
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        try:
            info[label] = f"{shutil.disk_usage(probe).free // (1024 * 1024)} MiB"
        except OSError:
            info[label] = "unknown"
    return info
