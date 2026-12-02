"""The way in for a front end: a graphical interface imports this module and nothing deeper.

    env, log_path = api.open_env()
    api.ops.list_ports(env)                      # what is plugged in; opens nothing
    api.ops.list_devices(env, port_path)         # asks one port what it is
    session = api.FlashSession(env, api.FlashOptions(file=path), my_ui)
    session.start()                              # returns at once; my_ui is called from a worker thread
    session.stop()                               # the stop button
    api.serialize.flash_result(session.result)   # anything shown, as plain data

`my_ui` implements ui.Ui. The rules it cannot bend are in the project specification.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Callable

from . import ops, serialize
from .config import load_settings, setup_logging
from .control import Control
from .devices import Env
from .flash import run_flash
from .messages import UserError
from .model import FlashOptions, FlashResult
from .ui import Phase, ProgressEvent, Question, Ui

log = logging.getLogger(__name__)

__all__ = ["Env", "FlashOptions", "FlashResult", "FlashSession", "Phase", "ProgressEvent", "Question", "Ui",
           "UserError", "open_env", "ops", "serialize"]


def open_env() -> tuple[Env, Path | None]:
    """Read the configuration and start the log file. Returns the environment and the log's path."""
    settings = load_settings()
    return Env(settings), setup_logging(settings)


class FlashSession:
    """One flash, from the first check to the verdict. Use it once.

    run() does the flash on the calling thread and raises what goes wrong, as the command
    line wants. start() does it on a worker thread and never raises: when it is over,
    exactly one of `result` and `error` is set and `on_done` is called from that thread.
    """

    def __init__(self, env: Env, opts: FlashOptions, ui: Ui,
                 on_done: Callable[["FlashSession"], None] | None = None) -> None:
        self.env, self.opts, self.ui, self.on_done = env, opts, ui, on_done
        self.control = Control(env.settings.interrupt_window)
        self.result: FlashResult | None = None
        self.error: UserError | None = None
        self._thread: threading.Thread | None = None
        self._used = False

    def _claim(self) -> None:
        if self._used:
            raise RuntimeError("a FlashSession runs once; make a new one for another flash")
        self._used = True

    def run(self) -> FlashResult:
        self._claim()
        self.result = run_flash(self.env, self.opts, self.ui, self.control)
        return self.result

    def start(self) -> None:
        self._claim()
        self._thread = threading.Thread(target=self._work, name="fpv-flasher-flash", daemon=False)
        self._thread.start()

    def _work(self) -> None:
        try:
            self.result = run_flash(self.env, self.opts, self.ui, self.control)
        except UserError as exc:
            self.error = exc
        except BaseException as exc:  # noqa: BLE001 - a worker thread must end with an answer
            log.exception("unexpected problem in a flash session")
            self.error = UserError("E_INTERNAL", detail=f"{type(exc).__name__}: {exc}", log="the log file")
        if self.on_done is not None:
            try:
                self.on_done(self)
            except Exception:  # noqa: BLE001
                log.exception("the front end failed in on_done")

    def stop(self) -> None:
        """The user asked to stop. Before the write this ends the flash with nothing changed.
        During the write it takes two requests close together; during the wait for the
        restart one request skips the wait. Safe from any thread."""
        self.control.press()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def wait(self, timeout: float | None = None) -> bool:
        """Block until a started flash is over. False if it is still running after `timeout`."""
        if self._thread is not None:
            self._thread.join(timeout)
        return not self.running
