"""A flash as a list of steps, for a wizard that takes them in order and for a menu that lets
the user pick one. Both use this one list and this one runner; neither can skip a step that a
later one rests on.

Nothing here prints or asks: a front end shows the steps and their marks, asks before a step,
and calls run(). The steps themselves are the same code the `flash` command runs (flash.Journey).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from . import catalog, ops
from .classify import Outcome
from .devices import DFU, Choose, Env, scan, select
from .firmware import load_firmware
from .flash import Journey, dfu_question
from .messages import UserError
from .model import FlashOptions, FlashResult
from .ui import Ui

log = logging.getLogger(__name__)

TODO, DONE, ATTENTION, FAILED, NOT_NEEDED = "todo", "done", "attention", "failed", "not_needed"


@dataclass(frozen=True)
class Step:
    key: str
    title: str
    question: str            # asked before the step is done
    touches: str             # what it does to the flight controller, in a few words
    needs: tuple[str, ...]   # the steps that must be done first


STEPS: tuple[Step, ...] = (
    Step("find", "Find the flight controller", "Look for the flight controller now?",
         "reads only", ()),
    Step("firmware", "Get the firmware", "Get the firmware now?",
         "reads only; may download", ("find",)),
    Step("check", "Check the computer, the flight controller and the firmware", "Run the checks now?",
         "reads only", ("firmware",)),
    Step("backup", "Back up the settings", "Back up the settings now?",
         "reads the settings; the flight controller restarts when you stop here", ("check",)),
    Step("dfu", "Restart into DFU mode", "Restart the flight controller into DFU mode now?",
         "restarts it into DFU mode", ("backup",)),
    Step("dfu_check", "Check the flight controller in DFU mode", "Check it in DFU mode and show the plan now?",
         "reads only", ("dfu",)),
    Step("write", "Write the firmware", "Write the firmware now? You will be asked to type a word to confirm.",
         "ERASES and writes the firmware", ("dfu_check",)),
    Step("verify", "Check the result: restart, firmware, sensors, settings", "",
         "reads; restarts once more", ("write",)),
)
_BY_KEY = {step.key: step for step in STEPS}
# Steps that may be done again, as long as the flight controller was not sent into DFU mode.
_REPEATABLE = ("find", "firmware", "check")


@dataclass(frozen=True)
class Mark:
    status: str = TODO
    note: str = ""


class Guide:
    """The state of one guided flash. Use it as a context manager: leaving it releases the
    serial port and the lock (which restarts a flight controller left in its command line)."""

    def __init__(self, env: Env, ui: Ui, choose: Choose, opts: FlashOptions | None = None, *,
                 file: Path | None = None, release: str | None = None, board: str | None = None,
                 options: tuple[str, ...] = (), on_status: Callable[[str], None] | None = None) -> None:
        """`file` is the user's own firmware file; without one, `release` (default: the newest
        stable one) is downloaded for the board. `opts.file` is filled in by the firmware step."""
        self.env, self.ui, self.choose = env, ui, choose
        self.opts = opts or FlashOptions(file=Path())
        self.given_file = file
        self.release, self.board, self.options, self.on_status = release, board, options, on_status
        self.marks: dict[str, Mark] = {step.key: Mark() for step in STEPS}
        self.journey: Journey | None = None
        self.download: catalog.Download | None = None
        self.result: FlashResult | None = None
        self.found_in_dfu = False

    def __enter__(self) -> "Guide":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        if self.journey is not None:
            self.journey.close()
            self.journey = None

    # ---- what can be done now ----------------------------------------------------
    @property
    def in_dfu(self) -> bool:
        return self.journey is not None and self.journey.progress.dfu_requested and not self.finished

    @property
    def finished(self) -> bool:
        """The write was attempted: nothing more can be done in this session."""
        return self.result is not None and self.result.outcome is not None \
            and self.result.outcome is not Outcome.CANCELLED

    def status(self, key: str) -> str:
        return self.marks[key].status

    def _settled(self, key: str) -> bool:
        return self.status(key) in (DONE, ATTENTION, NOT_NEEDED)

    def blocked(self, key: str) -> str:
        """Why a step cannot be done now, in words. Empty when it can."""
        step = _BY_KEY[key]
        if self.finished:
            return "This flash is over. Start again for another one."
        if key == "verify":
            return "It runs by itself right after the firmware is written, so a written firmware is never left unchecked."
        if self.status(key) == NOT_NEEDED:
            return self.marks[key].note or "Not needed."
        missing = [_BY_KEY[need].title for need in step.needs if not self._settled(need)]
        if missing:
            return f"First do: {missing[0]}."
        if self._settled(key):
            if key not in _REPEATABLE:
                return "Already done."
            if self.in_dfu:
                return "The flight controller is in DFU mode now, so this cannot be done again."
        return ""

    def next_step(self) -> Step | None:
        """The first step that is not done and can be done now."""
        for step in STEPS:
            if not self._settled(step.key) and not self.blocked(step.key):
                return step
        return None

    def question(self, key: str) -> str:
        if key == "dfu" and self.journey is not None and self.journey.prepared is not None:
            return dfu_question(self.journey.prepared).text.replace("Checks so far passed. ", "")
        return _BY_KEY[key].question

    def leaving_note(self) -> str:
        """What state the flight controller is left in when the user stops here."""
        if self.finished:
            return ""
        if self.in_dfu:
            return ("The flight controller is still in DFU mode and nothing was written: unplug and reconnect "
                    "it to return to normal use.")
        if self.status("backup") == DONE:
            return "Nothing was written. The flight controller is restarting normally."
        return "Nothing was changed on the flight controller."

    # ---- doing a step ------------------------------------------------------------
    def _mark(self, key: str, status: str, note: str = "") -> None:
        self.marks[key] = Mark(status, note)

    def _reset_from(self, key: str) -> None:
        """Doing an early step again makes everything after it unproven."""
        keys = [step.key for step in STEPS]
        for later in keys[keys.index(key):]:
            self._mark(later, TODO)
        if key in ("find", "firmware", "check"):
            self.close()
        if key == "find":
            self.found_in_dfu = False

    def run(self, key: str) -> None:
        """Do one step. Raises what goes wrong (the step is then marked failed); a stop request
        (KeyboardInterrupt) passes through with the step left as not done."""
        reason = self.blocked(key)
        if reason:
            raise RuntimeError(f"step {key!r} cannot run now: {reason}")
        self._reset_from(key)
        try:
            getattr(self, f"_do_{key}")()
        except KeyboardInterrupt:
            raise
        except UserError as exc:
            self._mark(key, FAILED, exc.rendered.what)
            raise
        except Exception as exc:
            self._mark(key, FAILED, f"{type(exc).__name__}: {exc}")
            raise

    def _do_find(self) -> None:
        chosen = select(scan(self.env, self.opts.port_path), self.opts.port_path, self.choose)
        self.opts = replace(self.opts, port_path=chosen.port_path)
        self.found_in_dfu = chosen.mode == DFU
        self._mark("find", DONE, chosen.describe())

    def _do_firmware(self) -> None:
        if self.given_file is not None:
            path = Path(self.given_file).expanduser()
            load_firmware(path)  # says what is wrong with it now; checked in full by the next step
            self.opts = replace(self.opts, file=path)
            self._mark("firmware", DONE, f"your file {path.name}")
            return
        got = self.download = ops.download_firmware(
            self.env, self.opts.port_path, self.choose, self.release or catalog.LATEST, self.board,
            self.options, self.on_status)
        self.opts = replace(self.opts, file=got.path, source=got.source, notices=got.notes)
        warned = any(note.level == "warning" for note in got.notes)
        self._mark("firmware", DONE,
                   f"{got.release} for {got.board}" + (" (already downloaded)" if got.reused else " (downloaded)")
                   + (", with a warning: read it above" if warned else ""))

    def _do_check(self) -> None:
        journey = self.journey = Journey(self.env, self.opts, self.ui)
        journey.check(with_backup=False)
        journey.show_new_checks()
        self.result = journey.result
        warnings = len(journey.gate.warnings)
        # A warning does not fail the step: it is shown, and again before the typed confirmation.
        self._mark("check", DONE, f"{len(journey.gate.checks)} checks, none failed"
                   + (f", {warnings} with a warning: read above" if warnings else ""))
        if journey.starts_in_dfu:
            self._mark("backup", NOT_NEEDED, "Not possible: the flight controller was already in DFU mode.")
            self._mark("dfu", NOT_NEEDED, "It was already in DFU mode.")
            journey.enter_dfu(ask=False)

    def _do_backup(self) -> None:
        journey = self.journey
        journey.backup()
        journey.show_new_checks()
        self._mark("backup", DONE, str(journey.result.backup_dir))

    def _do_dfu(self) -> None:
        self.journey.enter_dfu(ask=False)
        self._mark("dfu", DONE, f"in DFU mode on USB port {self.journey.progress.port_path}")

    def _do_dfu_check(self) -> None:
        self.journey.dfu_check()
        self._mark("dfu_check", DONE, "the plan is shown above")

    def _do_write(self) -> None:
        result = self.result = self.journey.write()
        outcome = result.outcome
        if outcome is Outcome.CANCELLED:
            self._mark("write", TODO, "not confirmed: nothing was written")
            return
        transfer = result.state("transfer")
        self._mark("write", DONE if transfer == "confirmed" else FAILED if outcome is Outcome.FLASH_FAILED
                   else ATTENTION, dict(result.lines).get("Transfer", ""))
        if outcome is Outcome.FLASH_FAILED:
            self._mark("verify", TODO, "not reached")
        else:
            self._mark("verify", DONE if outcome is Outcome.FLASH_SUCCESS else ATTENTION, outcome.summary)
