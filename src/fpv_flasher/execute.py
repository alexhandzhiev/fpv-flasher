"""Carrying out an approved plan: write, optionally read back, wait for the restart, judge.

Takes a FlashPlan, which only exists once the preflight gate has passed. Every way out of
here, including an unexpected problem in this program, ends in a recorded outcome.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path

from . import aftercheck
from .classify import Outcome, Transfer, classify_transfer, judge_identity, same_build
from .control import Control
from .devices import Env, wait_for_normal
from .dfu import DfuUtil, RunResult
from .firmware import FirmwareImage, sha256_file
from .messages import Rendered, render
from .model import FlashResult
from .msp import FcIdentity
from .plan import FlashPlan
from .records import remember_device, save_record
from .suit import sensors_lost
from .ui import OutputSafe, Phase, ProgressEvent, Ui

log = logging.getLogger(__name__)

_STILL_IN_DFU = "It is still in DFU mode: unplug and reconnect it to return to normal use."
# How a transfer that did not complete is described, and which message explains it.
_FAILURES = {
    Transfer.CANCELLED: ("stopped by you", "E_CANCELLED_DURING"),
    Transfer.STALLED: ("stalled", "E_STALL"),
    Transfer.NOT_STARTED: ("did not start", "E_FLASH_NOT_STARTED"),
    Transfer.ERASE_INTERRUPTED: ("FAILED during the full-chip erase", "E_ERASE_INTERRUPTED"),
    Transfer.INTERRUPTED: ("FAILED part-way", "E_FLASH_INTERRUPTED"),
}


@dataclass
class Job:
    """What the write needs besides the plan."""

    env: Env
    ui: Ui
    dfu: DfuUtil
    control: Control
    image: FirmwareImage
    identity: FcIdentity | None  # what the flight controller reported before the flash
    backup_dir: Path | None
    port_path: str
    instructions: str            # how to enter DFU mode by hand on this board
    record: dict                 # see records.new_record
    result: FlashResult


def execute(plan: FlashPlan, job: Job) -> FlashResult:
    """Call with stop requests held back (see control.InterruptGuard)."""
    ui = OutputSafe(job.ui)
    try:
        return _write_and_verify(plan, job, ui)
    except Exception as exc:  # noqa: BLE001
        log.exception("unexpected problem after writing started")
        ui.progress_done()
        job.result.fact("tool", "crashed", "stopped unexpectedly")
        return _finish(plan, job, Outcome.RESULT_UNCERTAIN, render(
            "E_WRITE_PHASE_CRASH", detail=f"{type(exc).__name__}: {exc}", instructions=job.instructions))


def _finish(plan: FlashPlan, job: Job, outcome: Outcome, *messages: Rendered) -> FlashResult:
    result, settings = job.result, job.env.settings
    result.outcome = outcome
    result.messages.extend(messages)
    after = result.identity_after
    save_record(settings, {**job.record, "status": outcome.value, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                           "board_after": after.board if after else "",
                           "firmware_after": after.firmware if after else "",
                           "codes": [message.code for message in result.messages]})
    if outcome is Outcome.FLASH_SUCCESS:
        remember_device(settings, job.record["usb_serial"], plan.alt.serial, after.board if after else "")
    return result


def _write(plan: FlashPlan, job: Job, ui: Ui) -> list[RunResult]:
    """One dfu-util run per block, stopping at the first that fails."""
    settings = job.env.settings

    def warn_interrupt() -> None:
        ui.message(render("W_INTERRUPT_GUARD", window=int(settings.interrupt_window)), "warning")

    runs: list[RunResult] = []
    total = len(plan.commands)
    ui.phase(Phase.WRITING)
    for index, command in enumerate(plan.commands):
        def show(stage: str, percent: int, index: int = index) -> None:
            ui.progress(ProgressEvent(stage, percent, index + 1, total))

        run = job.dfu.run(list(command), show, warn_interrupt, job.control)
        runs.append(run)
        if run.cancelled or run.stalled or (not run.transfer_complete and run.returncode != 0):
            break
    ui.progress_done()
    return runs


def _read_back(plan: FlashPlan, job: Job, ui: Ui) -> bool | None:
    """Read every block back and compare. True: all match. False: could not be completed.
    None: a block differs. Ends with the restart request the write left out."""
    settings, dfu, result = job.env.settings, job.dfu, job.result
    matched: bool | None = True
    total = len(plan.parts)
    ui.phase(Phase.READING_BACK)
    for index, part in enumerate(plan.parts):
        def show(stage: str, percent: int, index: int = index) -> None:
            ui.progress(ProgressEvent(stage, percent, index + 1, total))

        out = settings.image_dir / f"readback-{time.time_ns()}.bin"
        back = dfu.run(dfu.upload_command(plan.alt, part.address, len(part.data), out), show, None, job.control)
        ui.progress_done()
        try:
            if not (out.is_file() and out.stat().st_size == len(part.data)):
                reason = ("you stopped it" if back.cancelled else "it stopped making progress" if back.stalled
                          else f"dfu-util reported: {back.last_error()} (the device may be read-protected)")
                result.fact("readback", "not_completed", "not completed")
                result.messages.append(render("W_READBACK_UNAVAILABLE", detail=reason))
                matched = False
                break
            if sha256_file(out) != part.sha256:
                result.fact("readback", "differs", "DOES NOT MATCH")
                return None  # stays in DFU mode: do not start firmware known to be wrong
        finally:
            out.unlink(missing_ok=True)
    if matched:
        result.fact("readback", "matches", "matches the firmware file")
    leave_out = settings.image_dir / f"leave-{time.time_ns()}.bin"
    first = plan.parts[0]
    page = plan.alt.layout.page_size_at(first.address) or len(first.data)
    dfu.run(dfu.upload_command(plan.alt, first.address, min(page, len(first.data)), leave_out, leave=True),
            None, None, job.control)
    leave_out.unlink(missing_ok=True)
    return matched


def _write_and_verify(plan: FlashPlan, job: Job, ui: Ui) -> FlashResult:
    env, result, instructions = job.env, job.result, job.instructions
    settings = env.settings
    save_record(settings, {**job.record, "status": "started"})

    runs = _write(plan, job, ui)
    last = runs[-1]
    verdict = classify_transfer(runs, plan.full_erase)
    still_running = [render("E_STILL_RUNNING", instructions=instructions)] if last.still_running else []
    if verdict is Transfer.CANCELLED_UNTOUCHED:
        result.fact("transfer", verdict.value, "stopped by you before it began")
        return _finish(plan, job, Outcome.CANCELLED, render("I_CANCELLED_BEFORE", detail=_STILL_IN_DFU))
    if verdict in _FAILURES:
        line, code = _FAILURES[verdict]
        result.fact("transfer", verdict.value, line)
        return _finish(plan, job, Outcome.FLASH_FAILED,
                       render(code, detail=last.last_error(), instructions=instructions,
                              timeout=int(settings.stall_timeout)), *still_running)
    uncertain = verdict is Transfer.UNCERTAIN
    if uncertain:
        result.fact("transfer", verdict.value, "UNCERTAIN: dfu-util did not confirm the write in the usual way")
    else:
        blocks = "" if len(runs) == 1 else f", {len(runs)} blocks"
        result.fact("transfer", verdict.value, f"complete (dfu-util confirmed the write{blocks})")

    matched = False
    if plan.readback:
        read = _read_back(plan, job, ui)
        if read is None:
            return _finish(plan, job, Outcome.FLASH_FAILED, render("E_READBACK_DIFF", instructions=instructions))
        matched = read
        if matched:
            uncertain = False
    else:
        result.fact("readback", "not_requested", "not requested")

    ui.phase(Phase.WAITING_FOR_RESTART)
    after, device, still_dfu, stopped = wait_for_normal(env, job.port_path, settings.reconnect_timeout, job.control)
    result.identity_after = after
    configuration = ("NOT checked by this tool: go through the checklist below"
                     + (f". Backup: {job.backup_dir}" if job.backup_dir else ""))
    if after is None:
        if stopped:
            result.fact("restart", "skipped", "not checked (you skipped the wait)")
        else:
            result.fact("restart", "not_confirmed", "NOT confirmed")
        result.fact("identity", "not_verified", "not verified")
        result.fact("configuration", "not_checked", configuration)
        if uncertain:
            return _finish(plan, job, Outcome.RESULT_UNCERTAIN,
                           render("W_UNCONFIRMED_NO_RESTART", instructions=instructions))
        message = (render("W_WAIT_STOPPED") if stopped else render("W_STAYS_DFU") if still_dfu
                   else render("W_NO_RECONNECT", timeout=int(settings.reconnect_timeout)))
        return _finish(plan, job, Outcome.TRANSFER_COMPLETE_RESET_UNCONFIRMED, message)

    result.fact("restart", "confirmed", f"back in normal mode on {device}")
    identity_verdict, line, problems = judge_identity(job.image, job.identity, after, matched)
    result.fact("identity", identity_verdict, line)
    lost = sensors_lost(job.identity, after)
    if lost is None:
        result.fact("sensors", "not_compared", "not compared (the firmware before or after does not report them)")
    elif lost:
        result.fact("sensors", "lost", f"NOT DETECTED any more: {', '.join(lost)}")
        problems = [*problems, render("W_SENSOR_LOST", sensors=" and ".join(lost), board=job.identity.board,
                                      firmware=job.identity.firmware)]
    else:
        result.fact("sensors", "detected", f"detected as before: {', '.join(after.detected_sensors) or 'none'}")
    ui.phase(Phase.COMPARING_SETTINGS)
    kept = aftercheck.compare(env, device, after.family.command_line, job.backup_dir)
    result.fact("configuration", kept.state, kept.text)
    if kept.state == "changed":
        result.messages.append(render("W_SETTINGS_CHANGED", detail=kept.detail, backup=job.backup_dir,
                                      after=kept.after_file or "not saved"))
    if kept.state != "not_checked":
        # Leaving the command line restarted it; be back in normal mode before reporting.
        wait_for_normal(env, job.port_path, settings.reconnect_timeout, job.control)
    if job.identity and after.board != job.identity.board:
        result.messages.append(render("W_BOARD_CHANGED", reported=after.board, expected=job.identity.board))
    if uncertain:
        problems = [render("W_TRANSFER_UNCONFIRMED"), *problems]
    if identity_verdict == "mismatch" or uncertain:
        return _finish(plan, job, Outcome.RESULT_UNCERTAIN, *problems)
    if lost:
        return _finish(plan, job, Outcome.WRITTEN_SENSOR_MISSING, *problems)
    if identity_verdict == "unverified":
        return _finish(plan, job, Outcome.WRITTEN_IDENTITY_UNVERIFIED, render("W_IDENTITY_UNVERIFIED"))
    if same_build(job.image, job.identity, after):
        # Flashing what was already there: say so, and how much of the rest is as it was.
        parts = ["The sensors detected are the same." if lost is not None
                 else "The sensors could not be compared.",
                 {"unchanged": "The settings are the same.",
                  "changed": "The settings are NOT the same: see above."}.get(kept.state,
                                                                             "The settings could not be compared.")]
        return _finish(plan, job, Outcome.FLASH_SUCCESS,
                       render("I_SAME_BUILD", firmware=after.firmware, board=after.board, detail=" ".join(parts)))
    return _finish(plan, job, Outcome.FLASH_SUCCESS)
