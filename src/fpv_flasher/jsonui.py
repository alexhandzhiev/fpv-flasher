"""A user interface for programs: every event is one line of JSON, every answer one line of text.

Used by `fpv-flasher --json`. A graphical front end written in any language can run the
command, read events from its output and write answers to its input. Each line is an
object with an "event" field; the last one of a command is "result" or "error".
"""

from __future__ import annotations

import json
import sys
from typing import TextIO

from . import serialize
from .devices import Candidate
from .gate import Check
from .messages import Rendered
from .model import Advice
from .plan import PlanView
from .ui import Phase, ProgressEvent, Question

_YES = ("y", "yes", "true", "1")


class JsonUi:
    def __init__(self, out: TextIO | None = None, answers: TextIO | None = None) -> None:
        self._out = out if out is not None else sys.stdout
        self._answers = answers if answers is not None else sys.stdin

    def emit(self, event: str, data: dict | None = None) -> None:
        self._out.write(json.dumps({"event": event, **(data or {})}, ensure_ascii=False) + "\n")
        self._out.flush()

    def _answer(self) -> str | None:
        """One line from the caller, without its line ending. None: there is no more input."""
        line = self._answers.readline()
        return line.rstrip("\r\n") if line else None

    def briefing(self, items: list[Advice]) -> None:
        self.emit("briefing", {"items": [serialize.advice(item) for item in items]})

    def phase(self, phase: Phase) -> None:
        self.emit("phase", serialize.phase(phase))

    def check_started(self, stage: str, name: str) -> None:
        self.emit("check_started", {"stage": stage, "name": name})

    def check(self, check: Check) -> None:
        self.emit("check", serialize.check(check))

    def message(self, rendered: Rendered, level: str | None = None) -> None:
        self.emit("message", serialize.message(rendered, level))

    def report(self, checks: list[Check]) -> None:
        self.emit("checks", {"checks": [serialize.check(check) for check in checks]})

    def plan(self, view: PlanView) -> None:
        self.emit("plan", serialize.plan(view))

    def confirm(self, question: Question) -> bool:
        self.emit("question", serialize.question(question, "confirm"))
        answer = self._answer()
        return answer is not None and answer.strip().lower() in _YES

    def ask_text(self, question: Question) -> str | None:
        self.emit("question", serialize.question(question, "text"))
        return self._answer()

    def choose_device(self, candidates: list[Candidate]) -> Candidate | None:
        """The answer is the number of an option, counting from 1."""
        self.emit("question", {"key": "choose_device", "kind": "choice", "text": "Which flight controller?",
                               "options": [serialize.candidate(candidate) for candidate in candidates]})
        answer = (self._answer() or "").strip()
        if answer.isdigit() and 1 <= int(answer) <= len(candidates):
            return candidates[int(answer) - 1]
        return None

    def progress(self, event: ProgressEvent) -> None:
        self.emit("progress", serialize.progress(event))

    def progress_done(self) -> None:
        pass
