"""What the workflow needs from a user interface. The command line implements it; tests fake it.

Everything that crosses this boundary is data: a front end decides how it looks. Nothing
here is a sentence written for a terminal.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from .devices import Candidate
from .gate import Check
from .messages import Rendered
from .model import Advice
from .plan import PlanView

log = logging.getLogger(__name__)


class Phase(str, Enum):
    """Where a flash is. Announced once each, in this order; some are skipped."""

    CHECKS = "checks"                          # Stage A, before the flight controller is touched
    RESTARTING_TO_DFU = "restarting_to_dfu"    # the flight controller was asked to restart into DFU mode
    WAITING_FOR_DFU = "waiting_for_dfu"        # waiting for it to show up in DFU mode
    DFU_CHECKS = "dfu_checks"                  # Stage B
    CONFIRM = "confirm"                        # the plan is shown and the confirmation asked for
    WRITING = "writing"
    READING_BACK = "reading_back"
    WAITING_FOR_RESTART = "waiting_for_restart"  # written; a stop request here only skips the wait
    COMPARING_SETTINGS = "comparing_settings"  # reading the settings again; restarts it once more


@dataclass(frozen=True)
class Question:
    key: str           # stable name: "enter_dfu", "reflash_same_build", "confirm_flash", "install_rules", "setup",
                       # "confirm_restore", "restore_keep_rest"
    text: str          # the question in words
    expects: str = ""  # for a typed answer: the exact phrase that means yes


@dataclass(frozen=True)
class ProgressEvent:
    stage: str    # as dfu-util names it: "Erase", "Download", "Upload"
    percent: int
    step: int = 1   # which dfu-util run of this flash
    steps: int = 1

    @property
    def label(self) -> str:
        return self.stage if self.steps == 1 else f"{self.stage} {self.step}/{self.steps}"


class Ui(Protocol):
    def briefing(self, items: list[Advice]) -> None: ...  # before anything else: what to have in order
    def phase(self, phase: Phase) -> None: ...
    def check_started(self, stage: str, name: str) -> None: ...  # a check that can take time has begun
    def check(self, check: Check) -> None: ...  # one check just finished
    def message(self, rendered: Rendered, level: str | None = None) -> None: ...
    def report(self, checks: list[Check]) -> None: ...  # a stage's checks, complete
    def plan(self, view: PlanView) -> None: ...
    def confirm(self, question: Question) -> bool: ...
    # The text the user typed, or None when they gave no answer. The workflow, not the user
    # interface, decides whether it is the confirmation it asked for.
    def ask_text(self, question: Question) -> str | None: ...
    def choose_device(self, candidates: list[Candidate]) -> Candidate | None: ...
    def progress(self, event: ProgressEvent) -> None: ...
    def progress_done(self) -> None: ...


class OutputSafe:
    """A user interface whose display can fail without consequences.

    Used once writing has begun: from then on a problem showing something (a closed window,
    a broken terminal) must never change what happens to the flight controller or the
    verdict on the flash. Questions are not wrapped; none are asked in that phase.
    """

    _OUTPUT = ("briefing", "phase", "check_started", "check", "message", "report", "plan", "progress", "progress_done")

    def __init__(self, ui: Ui) -> None:
        self._ui = ui

    def __getattr__(self, name: str):  # noqa: ANN204
        target = getattr(self._ui, name)
        if name not in self._OUTPUT:
            return target

        def safe(*args: object, **kwargs: object) -> None:
            try:
                target(*args, **kwargs)
            except Exception:  # noqa: BLE001
                log.exception("the user interface failed in %s; carrying on", name)

        return safe
