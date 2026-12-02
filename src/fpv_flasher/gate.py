"""The preflight gate: checks, their results, and the rule for when a write is allowed."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from typing import Callable

from .messages import Rendered, UserError, render

log = logging.getLogger(__name__)


class Status(str, Enum):
    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    NOT_POSSIBLE = "NOT POSSIBLE"
    NOT_RUN = "NOT RUN"


@dataclass
class Check:
    stage: str
    name: str
    status: Status
    detail: str = ""
    message: Rendered | None = None


class PreflightError(UserError):
    def __init__(self, code: str, checks: list[Check]) -> None:
        failed = [c for c in checks if c.status is Status.FAIL]
        super().__init__(code, failed=len(failed), total=len(checks),
                         detail=failed[0].detail if failed else "")
        self.details = [c.message for c in failed if c.message]


class Gate:
    def __init__(self) -> None:
        self.checks: list[Check] = []
        self.on_check: Callable[[Check], None] | None = None  # told about each check as it finishes
        self.on_start: Callable[[str, str], None] | None = None  # told (stage, name) as a check begins

    def add(self, stage: str, name: str, status: Status, detail: str = "", message: Rendered | None = None) -> None:
        check = Check(stage, name, status, detail, message)
        self.checks.append(check)
        log.info("check [%s] %s: %s %s", stage, name, status.value, detail)
        if self.on_check is not None:
            self.on_check(check)

    def run(self, stage: str, name: str, fn: Callable[[], tuple[object, str]], needs: tuple = ()):  # noqa: ANN201
        if any(need is None for need in needs):
            self.add(stage, name, Status.NOT_RUN, "an earlier check failed")
            return None
        if self.on_start is not None:
            self.on_start(stage, name)
        try:
            value, detail = fn()
        except UserError as exc:
            self.add(stage, name, Status.FAIL, exc.rendered.what, exc.rendered)
            return None
        except Exception as exc:  # noqa: BLE001 - a check that cannot finish has not passed
            log.exception("check %r crashed", name)
            rendered = render("E_CHECK_CRASHED", check=name, detail=f"{type(exc).__name__}: {exc}")
            self.add(stage, name, Status.FAIL, rendered.what, rendered)
            return None
        self.add(stage, name, Status.PASS, detail)
        return value

    @property
    def failed(self) -> bool:
        return any(c.status is Status.FAIL for c in self.checks)

    @property
    def passed(self) -> bool:
        """Stated positively: both stages ran, and every check ended in a result that allows
        a write. A check that did not run has not passed."""
        allowed = (Status.PASS, Status.WARN, Status.NOT_POSSIBLE)
        return ({c.stage for c in self.checks} == {"A", "B"}
                and all(c.status in allowed for c in self.checks))

    @property
    def warnings(self) -> list[Check]:
        return [c for c in self.checks if c.status is Status.WARN]
