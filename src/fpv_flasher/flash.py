"""The flash workflow: preflight, enter DFU, confirm, write, verify.

Nothing is erased or written until every preflight check has passed.
"""

from __future__ import annotations

import logging
from contextlib import ExitStack
from dataclasses import dataclass, field

from . import __version__, preflight, system
from .classify import Outcome
from .control import Control, InterruptGuard, StopRequested
from .devices import DFU, Env, in_dfu, wait_for_dfu
from .execute import Job, execute
from .firmware import prune_images
from .gate import Gate, PreflightError
from .messages import Rendered, render
from .model import CONFIRM_WORD, CONFIRM_WORD_BLIND, FlashOptions, FlashResult, briefing
from .plan import build_plan, describe
from .records import new_record
from .ui import Phase, Question, Ui

log = logging.getLogger(__name__)

_KEEP_IMAGES = 20
_STILL_IN_DFU = "It is still in DFU mode: unplug and reconnect it to return to normal use."


@dataclass
class _Progress:
    """How far a flash has got: what a stop request means depends on it."""

    gate: Gate = field(default_factory=Gate)
    prepared: preflight.Prepared | None = None
    port_path: str = ""
    dfu_requested: bool = False  # the flight controller was told, or the user asked, to enter DFU
    in_dfu: bool = False         # ... and it was seen there


def run_flash(env: Env, opts: FlashOptions, ui: Ui, control: Control | None = None) -> FlashResult:
    """Flash one firmware file. `control` lets a front end without Ctrl-C ask for a stop."""
    with Journey(env, opts, ui, control) as journey:
        try:
            return journey.run_all()
        except KeyboardInterrupt as stop:
            # Only reachable before the write: during it, stop requests are held back.
            return journey.stopped(stop)


def _stopped(env: Env, progress: _Progress, stop: KeyboardInterrupt) -> FlashResult:
    prepared = progress.prepared
    result = FlashResult(Outcome.CANCELLED, progress.gate.checks,
                         identity_before=prepared.identity if prepared else None,
                         backup_dir=prepared.backup.directory if prepared and prepared.backup else None)
    now_dfu = progress.in_dfu
    if progress.dfu_requested and not now_dfu:
        try:
            now_dfu = in_dfu(env, progress.port_path)
        except Exception:  # noqa: BLE001
            log.exception("could not look for the device after a stop")
    if now_dfu:
        result.messages.append(render("I_STOPPED_IN_DFU"))
    elif progress.dfu_requested:
        result.messages.append(render(
            "I_STOPPED_EARLY", detail="If the flight controller does not start normally, unplug and reconnect it."))
    elif isinstance(stop, StopRequested):
        restarting = prepared is not None and prepared.session is not None
        result.messages.append(render(
            "I_STOPPED_EARLY", detail="The flight controller is restarting normally." if restarting else ""))
    else:
        raise stop  # Ctrl-C before the flight controller was asked to do anything: the caller's to report
    return result


def dfu_question(prepared: preflight.Prepared) -> Question:
    """What is asked before the flight controller is sent into DFU mode."""
    if prepared.already_installed:
        return Question("reflash_same_build",
                        f"This firmware is already on the flight controller: {prepared.identity.firmware}, the "
                        "same build. Flash it again anyway? It restarts into DFU mode now, and afterwards the "
                        "sensors and settings are compared with what they are now.")
    return Question("enter_dfu", "Checks so far passed. Restart the flight controller into DFU mode now?")


def _enter_dfu(env: Env, ui: Ui, control: Control, progress: _Progress, ask: bool = True) -> bool:
    """Get a flight controller that is running normally into DFU mode. False: the user declined."""
    prepared, settings = progress.prepared, env.settings
    identity, session = prepared.identity, prepared.session
    if ask and not ui.confirm(dfu_question(prepared)):
        return False
    wait = settings.dfu_appear_timeout
    progress.dfu_requested = True
    if identity.family.restarts_to_dfu:
        ui.phase(Phase.RESTARTING_TO_DFU)
        try:
            session.restart_to_dfu(identity.family.command_line.restart_to_dfu)
        except Exception:  # noqa: BLE001
            # The port can report an error as the flight controller restarts: whether it
            # reached DFU mode is decided by looking for it, below.
            log.info("serial error while requesting the restart into DFU", exc_info=True)
    else:
        ui.message(render("I_MANUAL_DFU", instructions=prepared.instructions), "info")
        wait *= 3
    session.close()  # releases the serial port; leaves the command line if still in it
    ui.phase(Phase.WAITING_FOR_DFU)
    wait_for_dfu(env, progress.port_path, wait, prepared.instructions, control)
    return True


class Journey:
    """One flash, as the steps it consists of. run_all() is the whole of it; a front end that
    lets the user take one step at a time calls them itself, in this order:

        check()      Stage A: the computer, the flight controller and the file. Changes nothing.
        backup()     saves the settings; leaves the command line open for the next step
        enter_dfu()  restarts the flight controller into DFU mode
        dfu_check()  Stage B, then the plan is shown
        write()      asks for the typed confirmation, writes, and verifies the result

    Each step refuses to run before the ones it rests on. Use it as a context manager: leaving
    it releases the lock and the serial port, however far it got.
    """

    def __init__(self, env: Env, opts: FlashOptions, ui: Ui, control: Control | None = None) -> None:
        self.env, self.opts, self.ui = env, opts, ui
        self.control = control or Control(env.settings.interrupt_window)
        self.lock = system.FlashLock(env.settings)
        self.progress = _Progress()
        self.progress.gate.on_check = ui.check
        self.progress.gate.on_start = ui.check_started
        self.stack = ExitStack()
        self.stack.callback(self.lock.release)
        self.result: FlashResult | None = None
        self.plan = None
        self.word = ""
        self._reported = 0
        self._done: list[str] = []

    def __enter__(self) -> "Journey":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self.stack.close()

    # ---- helpers -----------------------------------------------------------------
    @property
    def gate(self) -> Gate:
        return self.progress.gate

    @property
    def prepared(self) -> preflight.Prepared | None:
        return self.progress.prepared

    @property
    def starts_in_dfu(self) -> bool:
        """The flight controller was already in DFU mode when it was found: no backup is possible."""
        return self.prepared is not None and self.prepared.chosen is not None and self.prepared.chosen.mode == DFU

    def _needs(self, step: str, *earlier: str) -> None:
        missing = [name for name in earlier if name not in self._done]
        if missing or step in self._done:
            raise RuntimeError(f"step {step!r} cannot run now (done so far: {self._done})")

    def _blocked(self, code: str) -> PreflightError:
        self.ui.report(self.gate.checks)
        return PreflightError(code, self.gate.checks)

    def show_new_checks(self) -> None:
        """Report the checks made since the last report."""
        checks = self.gate.checks
        self.ui.report(checks[self._reported:])
        self._reported = len(checks)

    def stopped(self, stop: KeyboardInterrupt) -> FlashResult:
        """The result of a stop request before the write. Raises `stop` again when the flight
        controller was not yet asked to do anything."""
        return _stopped(self.env, self.progress, stop)

    # ---- the steps ---------------------------------------------------------------
    def check(self, with_backup: bool = True) -> FlashResult | None:
        """Stage A. Returns the result when that is all there is to do (a dry run)."""
        self._needs("check")
        env, opts, ui, gate = self.env, self.opts, self.ui, self.gate
        ui.briefing(briefing(opts))
        ui.phase(Phase.CHECKS)
        prepared = self.progress.prepared = preflight.stage_a(env, opts, gate, self.lock, ui, self.stack,
                                                              with_backup=with_backup)
        backup = prepared.backup
        self.result = FlashResult(None, gate.checks, identity_before=prepared.identity,
                                  backup_dir=backup.directory if backup else None)
        if gate.failed:
            raise self._blocked("E_PREFLIGHT")
        if opts.dry_run:
            if prepared.chosen.mode == DFU:
                preflight.stage_b(env, gate, prepared.dfu, prepared.chosen.port_path, prepared.image, opts.sudo,
                                  self.control)
            ui.report(gate.checks)
            if gate.failed:
                raise PreflightError("E_PREFLIGHT_DFU", gate.checks)
            self.result.outcome = Outcome.DRY_RUN_PASSED
            return self.result
        self._done.append("check")
        if with_backup or self.starts_in_dfu:
            self._done.append("backup")  # taken within Stage A, or not possible in DFU mode
        return None

    def backup(self) -> None:
        """Save the settings, when check() was told to leave that for later."""
        self._needs("backup", "check")
        preflight.take_backup(self.env, self.opts, self.gate, self.prepared, self.stack)
        if self.gate.failed:
            raise self._blocked("E_PREFLIGHT")
        self.result.backup_dir = self.prepared.backup.directory
        self._done.append("backup")

    def enter_dfu(self, ask: bool = True) -> bool:
        """False: the user declined, and the result says so."""
        self._needs("enter_dfu", "check", "backup")
        self.control.raise_if_stopped()
        progress, prepared = self.progress, self.prepared
        progress.port_path = prepared.chosen.port_path
        if self.starts_in_dfu:
            progress.dfu_requested = True
        else:
            if self._reported == 0:
                self.show_new_checks()
            if not _enter_dfu(self.env, self.ui, self.control, progress, ask):
                self.result.outcome = Outcome.CANCELLED
                self.result.messages.append(render("I_CANCELLED_BEFORE", detail="It is restarting normally."))
                return False
        progress.in_dfu = True
        self._done.append("enter_dfu")
        return True

    def dfu_check(self) -> None:
        """Stage B, the plan, and what will be asked for as confirmation."""
        self._needs("dfu_check", "enter_dfu")
        env, opts, ui, gate, prepared = self.env, self.opts, self.ui, self.gate, self.prepared
        port_path, image, identity, backup = (self.progress.port_path, prepared.image, prepared.identity,
                                              prepared.backup)
        ui.phase(Phase.DFU_CHECKS)
        target = preflight.stage_b(env, gate, prepared.dfu, port_path, image, opts.sudo, self.control)
        if gate.failed:
            raise self._blocked("E_PREFLIGHT_DFU")
        self.show_new_checks()
        preflight.known_device_check(env, gate, target, prepared.normal_serial)

        plan = self.plan = build_plan(gate, prepared.dfu, target, opts.full_erase, opts.readback)
        profile = prepared.profile
        warnings: list[Rendered | str] = [c.message or c.detail for c in gate.warnings] + prepared.warnings
        if plan.merged:
            warnings.append("Some blocks of the file share an erase page and are written together; "
                            "the gap between them is erased and left blank.")
        warnings.append("The existing firmware will be erased.")
        self.word = CONFIRM_WORD if identity is not None and backup is not None else CONFIRM_WORD_BLIND
        ui.phase(Phase.CONFIRM)
        ui.plan(describe(plan, target, image, identity, (profile.name if profile else "") or "",
                         backup.directory if backup else None, port_path, opts.address is not None,
                         warnings, self.word))
        prune_images(env.settings.image_dir, {part.path for part in plan.parts}, _KEEP_IMAGES)
        self._done.append("dfu_check")

    def write(self) -> FlashResult:
        """Ask for the typed confirmation, write, wait for the restart and verify."""
        self._needs("write", "dfu_check")
        env, ui, prepared, plan, result = self.env, self.ui, self.prepared, self.plan, self.result
        port_path, image, identity, backup = (self.progress.port_path, prepared.image, prepared.identity,
                                              prepared.backup)
        # The comparison is made here, not by the user interface: no front end can say "confirmed"
        # without passing on what was actually typed.
        word = self.word
        answer = ui.ask_text(Question("confirm_flash", f"Type {word} to continue", expects=word))
        if answer is None or answer.strip() != word:
            result.outcome = Outcome.CANCELLED
            result.messages.append(render("I_CANCELLED_BEFORE", detail=_STILL_IN_DFU))
            return result

        self.control.raise_if_stopped()
        preflight.last_look(env, prepared.dfu, plan, port_path)

        record = new_record(
            port_path=port_path, image_sha256=image.image_sha256, file=str(image.source),
            board_before=identity.board if identity else "", expected_version=image.name_version or "",
            firmware_before=identity.firmware if identity else "",
            usb_serial=prepared.normal_serial, dfu_serial=plan.alt.serial,
            blocks=[{"address": f"{part.address:#010x}", "bytes": len(part.data), "sha256": part.sha256}
                    for part in plan.parts],
            full_erase=plan.full_erase, readback=plan.readback,
            backup=str(backup.directory) if backup else "", tool_version=__version__)
        job = Job(env, ui, prepared.dfu, self.control, image, identity, backup.directory if backup else None,
                  port_path, prepared.instructions, record, result)
        self._done.append("write")
        # From here until the result is known, stop requests are held back and every way out,
        # including an unexpected problem in this program, ends in a recorded and explained outcome.
        with InterruptGuard(self.control):
            return execute(plan, job)

    def run_all(self) -> FlashResult:
        finished = self.check()
        if finished is not None:
            return finished
        if not self.enter_dfu():
            return self.result
        self.dfu_check()
        return self.write()
