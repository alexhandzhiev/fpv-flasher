"""Finding flight controllers, choosing one, and waiting for it to change mode."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Callable

from . import detect, net, system
from .config import Settings
from .control import Control
from .messages import UserError
from .msp import FcIdentity, MspClient, SerialTransport, Transport

log = logging.getLogger(__name__)

NORMAL, DFU = "NORMAL", "DFU"


@dataclass
class Env:
    settings: Settings
    list_usb: Callable[[], list[detect.UsbDevice]] = detect.list_usb_devices
    list_serial: Callable[[], list[detect.SerialPort]] = detect.list_serial_ports
    can_open_usb: Callable[[detect.UsbDevice], bool] = detect.can_open_usb
    open_transport: Callable[[str], Transport] | None = None
    sleep: Callable[[float], None] = time.sleep
    # Administrator rights. The defaults ask through sudo on the terminal; a front end with
    # no terminal supplies its own (an askpass helper, pkexec).
    authenticate: Callable[[], bool] = system.sudo_authenticate
    run_privileged: Callable[[list[str], str | None], bool] = system.sudo_run
    # One HTTPS request: (url, body to POST or None, timeout) -> (status, content).
    http: Callable[[str, bytes | None, float], tuple[int, bytes]] = net.request

    def transport(self, device: str) -> Transport:
        if self.open_transport is not None:
            return self.open_transport(device)
        return SerialTransport(device, self.settings.baudrate)


@dataclass
class Candidate:
    mode: str
    port_path: str
    usb: detect.UsbDevice | None = None
    serial: detect.SerialPort | None = None
    identity: FcIdentity | None = None
    problem: UserError | None = None

    @property
    def usable(self) -> bool:
        return self.mode == DFU or self.identity is not None

    def describe(self) -> str:
        if self.mode == DFU:
            usb = self.usb
            return f"DFU mode, USB port {self.port_path}, {usb.label if usb else ''} [{usb.usb_id if usb else ''}] serial {usb.serial if usb and usb.serial else 'none'}"
        ident = self.identity
        where = self.serial.device if self.serial else ""
        if ident:
            return f"Normal mode, USB port {self.port_path}, {where}: {ident.board}, {ident.firmware}"
        return f"Serial device, USB port {self.port_path}, {where}: not responding as a flight controller"


def identify_port(env: Env, device: str) -> FcIdentity:
    transport = env.transport(device)
    try:
        return MspClient(transport, env.settings.msp_timeout, device).identify()
    finally:
        transport.close()


def scan(env: Env, only_port_path: str | None = None) -> list[Candidate]:
    """Everything that could be a flight controller, in either mode.

    Finding out whether a serial port is a flight controller means opening it and sending a
    request, which disturbs other devices (some restart when their port is opened). When the
    user has named a USB port, nothing else is opened.
    """
    usb = {dev.port_path: dev for dev in env.list_usb()}
    found: list[Candidate] = [Candidate(DFU, dev.port_path, usb=dev) for dev in usb.values()
                              if dev.is_dfu and only_port_path in (None, dev.port_path)]
    for port in env.list_serial():
        path = port.port_path or port.device
        if only_port_path is not None and path != only_port_path:
            continue
        cand = Candidate(NORMAL, path, usb=usb.get(path), serial=port)
        if not port.accessible:
            cand.problem = UserError("E_NO_ACCESS_SERIAL", port=port.device)
        else:
            try:
                cand.identity = identify_port(env, port.device)
            except UserError as exc:
                cand.problem = exc
            except OSError as exc:  # one misbehaving port must not hide the others
                log.info("could not probe %s: %r", port.device, exc)
                cand.problem = UserError("E_SERIAL_LOST", port=port.device)
        found.append(cand)
    return found


Choose = Callable[[list[Candidate]], "Candidate | None"]


def select(candidates: list[Candidate], port_path: str | None, choose: Choose) -> Candidate:
    """The one device to work on. `choose` asks the user when there are several."""
    usable = [c for c in candidates if c.usable]
    if port_path:
        usable = [c for c in usable if c.port_path == port_path]
        if not usable:
            blocked = [c for c in candidates if c.port_path == port_path and c.problem]
            if blocked:
                raise blocked[0].problem
            raise UserError("E_UNKNOWN_PORT_PATH", port_path=port_path)
    if not usable:
        problems = [c.problem for c in candidates if c.problem]
        for wanted in ("E_NO_ACCESS_SERIAL", "E_PORT_BUSY"):
            for problem in problems:
                if problem.code == wanted:
                    raise problem
        if problems:
            raise problems[0]
        raise UserError("E_NO_DEVICE")
    if len(usable) == 1:
        return usable[0]
    chosen = choose(usable)
    if chosen is None:
        raise UserError("E_MULTIPLE", count=len(usable))
    return chosen


def in_dfu(env: Env, port_path: str) -> bool:
    return any(dev.is_dfu and dev.port_path == port_path for dev in env.list_usb())


def wait_for_dfu(env: Env, port_path: str, timeout: float, instructions: str,
                 control: Control | None = None) -> detect.UsbDevice:
    deadline = time.monotonic() + timeout
    while True:
        if control is not None:
            control.raise_if_stopped()
        for dev in env.list_usb():
            if dev.is_dfu and dev.port_path == port_path:
                return dev
        if time.monotonic() >= deadline:
            raise UserError("E_NOT_IN_DFU", timeout=int(timeout), instructions=instructions)
        env.sleep(0.25)


def wait_for_normal(env: Env, port_path: str, timeout: float,
                    control: Control | None = None) -> tuple[FcIdentity | None, str, bool, bool]:
    """Wait for the FC to answer MSP on the same USB port.

    Returns (identity, device, still_in_dfu, stopped_by_user). Errors while it starts up are
    expected (the port appears before the firmware answers) and are never fatal here.
    """
    deadline = time.monotonic() + timeout
    presses = len(control.presses) if control else 0
    stopped = False
    while True:
        try:
            for port in env.list_serial():
                if port.port_path == port_path and port.accessible:
                    try:
                        return identify_port(env, port.device), port.device, False, False
                    except UserError:
                        pass  # still starting up
        except Exception:  # noqa: BLE001 - the port list changes under us while the FC restarts
            log.exception("problem while waiting for the flight controller")
        stopped = control is not None and len(control.presses) > presses
        if stopped or time.monotonic() >= deadline:
            try:
                still_dfu = any(d.is_dfu and d.port_path == port_path for d in env.list_usb())
            except Exception:  # noqa: BLE001
                log.exception("could not list USB devices")
                still_dfu = False
            return None, "", still_dfu, stopped
        env.sleep(0.5)
