"""Stop requests from the user, whatever the front end.

A command line turns Ctrl-C into a press; a graphical front end calls press() from its own
stop button. The code doing the work decides what a press means at that moment.
"""

from __future__ import annotations

import signal
import threading
import time


class StopRequested(KeyboardInterrupt):
    """Raised before anything is written when the user asked to stop.

    A kind of KeyboardInterrupt, so it travels the same way as Ctrl-C at that stage.
    """


class Control:
    def __init__(self, window: float = 5.0) -> None:
        self.window = float(window)
        self.presses: list[float] = []

    def press(self) -> None:
        """Record one stop request. Safe to call from another thread or a signal handler."""
        self.presses.append(time.monotonic())

    def abort_requested(self) -> bool:
        """Two presses close together, the second one recent."""
        now = time.monotonic()
        return len([t for t in self.presses if now - t <= self.window]) >= 2

    def raise_if_stopped(self) -> None:
        """For the steps before the write, where a single request is enough to stop."""
        if self.presses:
            raise StopRequested


class InterruptGuard:
    """Holds Ctrl-C back while firmware is being written.

    While active, Ctrl-C does not stop the program: each one becomes a press on the control.
    Use it around the whole write-to-verify phase, so a press between two dfu-util runs is
    not mistaken for "nothing was being written". Off the main thread it installs nothing:
    there the front end presses the control itself.
    """

    def __init__(self, control: Control) -> None:
        self.control = control
        self._previous = None
        self._installed = False

    def __enter__(self) -> Control:
        if threading.current_thread() is threading.main_thread():
            self._previous = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, lambda *_: self.control.press())
            self._installed = True
        return self.control

    def __exit__(self, *_: object) -> None:
        if self._installed:
            signal.signal(signal.SIGINT, self._previous if self._previous is not None else signal.SIG_DFL)
            self._installed = False
