"""dfu-util wrapper: device listing, memory layout parsing, transfers with live progress.

Every device-specific value used here (USB path, serial, alternate interface,
address) is passed in by the caller after being detected; none is built in.
"""

from __future__ import annotations

import logging
import os
import pty
import re
import select
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .control import Control, InterruptGuard

log = logging.getLogger(__name__)

_FOUND_RE = re.compile(
    r'Found (?P<kind>DFU|Runtime): \[(?P<vid>[0-9a-fA-F]{4}):(?P<pid>[0-9a-fA-F]{4})\]'
    r'.*?devnum=(?P<devnum>\d+), cfg=(?P<cfg>\d+), intf=(?P<intf>\d+), '
    r'path="(?P<path>[^"]*)", alt=(?P<alt>\d+), name="(?P<name>.*)", serial="(?P<serial>[^"]*)"'
)
_CANNOT_OPEN_RE = re.compile(
    r"Cannot open DFU device (?P<vid>[0-9a-fA-F]{4}):(?P<pid>[0-9a-fA-F]{4})"
    r"(?: found on devnum (?P<devnum>\d+))?(?: \((?P<reason>[^)]*)\))?"
)
_SECTOR_RE = re.compile(r"^\s*(\d+)\*(\d+)([ BKM]?)([a-g])\s*$")
_PROGRESS_RE = re.compile(r"(Erase|Download|Upload)\s*\[[^\]]*\]\s*(\d+)%")
_MULTIPLIER = {"": 1, " ": 1, "B": 1, "K": 1024, "M": 1024 * 1024}


@dataclass(frozen=True)
class Segment:
    start: int
    end: int  # exclusive
    page_size: int
    readable: bool
    erasable: bool
    writable: bool


@dataclass
class Layout:
    name: str
    segments: list[Segment]

    def writable_span(self, address: int) -> int:
        """Bytes of contiguous erasable+writable memory starting at address (0 if none)."""
        span = 0
        cursor = address
        for seg in sorted(self.segments, key=lambda s: s.start):
            if seg.end <= cursor:
                continue
            if seg.start > cursor or not (seg.writable and seg.erasable):
                break
            span += seg.end - cursor
            cursor = seg.end
        return span

    def flash_regions(self) -> list[tuple[int, int]]:
        """Contiguous erasable+writable regions as (start, size)."""
        regions: list[tuple[int, int]] = []
        for seg in sorted(self.segments, key=lambda s: s.start):
            if not (seg.writable and seg.erasable):
                continue
            if regions and regions[-1][0] + regions[-1][1] == seg.start:
                regions[-1] = (regions[-1][0], regions[-1][1] + seg.end - seg.start)
            else:
                regions.append((seg.start, seg.end - seg.start))
        return regions

    def page_start(self, address: int) -> int | None:
        """Start of the erase page containing address."""
        for seg in self.segments:
            if seg.start <= address < seg.end:
                return seg.start + ((address - seg.start) // seg.page_size) * seg.page_size
        return None

    def erase_range(self, address: int, length: int) -> tuple[int, int] | None:
        """The whole pages (start, end) that writing `length` bytes at `address` erases."""
        last = address + length - 1
        first_page, last_page, size = self.page_start(address), self.page_start(last), self.page_size_at(last)
        if first_page is None or last_page is None or size is None:
            return None
        return first_page, last_page + size

    def regular(self) -> bool:
        """True when pages are power-of-two sized and aligned, which is what the page
        arithmetic here and in dfu-util both assume."""
        return all(seg.page_size & (seg.page_size - 1) == 0 and seg.start % seg.page_size == 0
                   for seg in self.segments if seg.writable and seg.erasable)

    def page_size_at(self, address: int) -> int | None:
        for seg in self.segments:
            if seg.start <= address < seg.end:
                return seg.page_size
        return None


@dataclass
class DfuAlt:
    kind: str  # "DFU" or "Runtime"
    vid: str
    pid: str
    devnum: int
    cfg: int
    intf: int
    path: str
    alt: int
    name: str
    serial: str
    layout: Layout | None


@dataclass
class DfuListing:
    alts: list[DfuAlt] = field(default_factory=list)
    cannot_open: list[dict[str, str]] = field(default_factory=list)
    raw: str = ""


def parse_layout(name: str) -> Layout | None:
    """Parse a DfuSe memory layout string such as '@Name /0xADDR/N*SIZEKg,...'.

    Returns None when the string is not a DfuSe layout.
    """
    if not name.startswith("@"):
        return None
    parts = name.split("/")
    if len(parts) < 3 or len(parts) % 2 == 0:
        return None
    label = parts[0][1:].strip()
    segments: list[Segment] = []
    for index in range(1, len(parts), 2):
        try:
            address = int(parts[index].strip(), 16)
        except ValueError:
            return None
        for spec in parts[index + 1].split(","):
            match = _SECTOR_RE.match(spec)
            if not match:
                return None
            count, size, mult, kind = match.groups()
            page = int(size) * _MULTIPLIER[mult]
            if page <= 0 or int(count) <= 0:
                return None
            flags = ord(kind) & 7
            length = int(count) * page
            segments.append(
                Segment(
                    start=address,
                    end=address + length,
                    page_size=page,
                    readable=bool(flags & 1),
                    erasable=bool(flags & 2),
                    writable=bool(flags & 4),
                )
            )
            address += length
    if not segments:
        return None
    return Layout(label, segments)


def parse_listing(text: str) -> DfuListing:
    listing = DfuListing(raw=text)
    for line in text.splitlines():
        found = _FOUND_RE.search(line)
        if found:
            listing.alts.append(
                DfuAlt(
                    kind=found["kind"],
                    vid=found["vid"].lower(),
                    pid=found["pid"].lower(),
                    devnum=int(found["devnum"]),
                    cfg=int(found["cfg"]),
                    intf=int(found["intf"]),
                    path=found["path"],
                    alt=int(found["alt"]),
                    name=found["name"],
                    serial=found["serial"] if found["serial"] != "UNKNOWN" else "",
                    layout=parse_layout(found["name"]),
                )
            )
            continue
        denied = _CANNOT_OPEN_RE.search(line)
        if denied:
            listing.cannot_open.append({k: v or "" for k, v in denied.groupdict().items()})
    return listing


@dataclass
class RunResult:
    command: list[str]
    returncode: int | None
    output: str
    stalled: bool = False
    cancelled: bool = False
    # dfu-util could not be stopped and may still be running (seen with --sudo).
    still_running: bool = False

    @property
    def erase_done(self) -> bool:
        return re.search(r"Erase\s+done", self.output) is not None

    @property
    def download_done(self) -> bool:
        return re.search(r"Download\s+done", self.output) is not None

    @property
    def file_downloaded(self) -> bool:
        return "File downloaded successfully" in self.output

    @property
    def transfer_complete(self) -> bool:
        return self.download_done and self.file_downloaded

    @property
    def write_started(self) -> bool:
        """True unless the output proves dfu-util stopped before it could change the flash.

        dfu-util announces a mass erase or a download before it sends the first command that
        modifies memory, so those announcements already count as "may have been changed".
        """
        return (
            "Performing mass erase" in self.output
            or "Downloading element to address" in self.output
            or re.search(r"(Erase|Download)\s*\[", self.output) is not None
            or self.erase_done
        )

    @property
    def download_started(self) -> bool:
        return re.search(r"Download\s*\[", self.output) is not None

    @property
    def upload_done(self) -> bool:
        return re.search(r"Upload\s+done", self.output) is not None

    @property
    def leave_requested(self) -> bool:
        return "Submitting leave request" in self.output

    @property
    def leave_status_error(self) -> bool:
        """The known harmless error: the device restarted before answering the status request."""
        if not self.leave_requested:
            return False
        tail = self.output.split("Submitting leave request", 1)[1]
        return "get_status" in tail

    @property
    def clean_exit(self) -> bool:
        """Exit status 0, or the one non-zero exit that is expected after a restart request."""
        return self.returncode == 0 or self.leave_status_error

    def last_error(self) -> str:
        lines = [ln.strip() for ln in self.output.replace("\r", "\n").splitlines() if ln.strip()]
        # dfu-util prints "status(0) = No error condition is present" on every run: not an error.
        # Nor is the notice about a missing DFU suffix, printed for every plain binary file.
        lines = [ln for ln in lines if "no error condition" not in ln.lower() and "dfu suffix" not in ln.lower()]
        for prefix in ("dfu-util: ", "sudo: "):
            for line in reversed(lines):
                if line.startswith(prefix):
                    return line.removeprefix("dfu-util: ")
        for line in reversed(lines):
            if "error" in line.lower() or "cannot" in line.lower() or "no dfu" in line.lower():
                return line
        return lines[-1] if lines else "no output"


ProgressFn = Callable[[str, int], None]


class DfuUtil:
    """Runs dfu-util. `sudo` elevates only these subprocesses, never the tool itself."""

    # Seconds to wait for dfu-util to end after asking it to stop, and after forcing it.
    stop_wait = 10.0
    kill_wait = 5.0

    def __init__(self, binary: str, sudo: bool = False, list_timeout: float = 15.0,
                 stall_timeout: float = 90.0, interrupt_window: float = 5.0) -> None:
        self.binary = binary
        self.sudo = sudo
        self.list_timeout = float(list_timeout)
        self.stall_timeout = float(stall_timeout)
        self.interrupt_window = float(interrupt_window)

    def _prefix(self) -> list[str]:
        return ["sudo", "-n", self.binary] if self.sudo else [self.binary]

    # -- commands ---------------------------------------------------------
    def list_command(self) -> list[str]:
        return [*self._prefix(), "-l"]

    def _select(self, alt: DfuAlt) -> list[str]:
        args = ["-p", alt.path]
        if alt.serial:
            args += ["-S", alt.serial]
        args += ["-a", str(alt.alt)]
        return args

    def download_command(self, alt: DfuAlt, address: int, image: Path, *, leave: bool, full_erase: bool) -> list[str]:
        spec = f"{address:#010x}"
        if full_erase:
            spec += ":mass-erase:force"
        if leave:
            spec += ":leave"
        return [*self._prefix(), *self._select(alt), "-s", spec, "-D", str(image)]

    def upload_command(self, alt: DfuAlt, address: int, length: int, out: Path, *, leave: bool = False) -> list[str]:
        spec = f"{address:#010x}:{length}"
        if leave:
            spec += ":leave"
        return [*self._prefix(), *self._select(alt), "-s", spec, "-U", str(out)]

    # -- execution --------------------------------------------------------
    def list_devices(self) -> DfuListing:
        cmd = self.list_command()
        log.info("run: %s", cmd)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self.list_timeout,
                                  stdin=subprocess.DEVNULL, check=False)
            text = proc.stdout + proc.stderr
        except subprocess.TimeoutExpired as exc:
            text = (exc.stdout or b"").decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        except OSError as exc:
            text = f"could not start {cmd[0]}: {exc.strerror or exc}\n"
        log.info("output:\n%s", text)
        return parse_listing(text)

    def run(self, cmd: list[str], on_progress: ProgressFn | None = None,
            on_interrupt: Callable[[], None] | None = None,
            control: Control | None = None) -> RunResult:
        """Run a transfer, streaming progress. Ctrl-C must be pressed twice to abort.

        The transfer is only ever stopped on purpose (double Ctrl-C or a stall). A problem in
        this program while it is running never stops dfu-util: the transfer is left to finish.
        """
        if control is None:
            with InterruptGuard(Control(self.interrupt_window)) as own:
                return self.run(cmd, on_progress, on_interrupt, own)
        guard = control

        log.info("run: %s", cmd)
        if guard.abort_requested():
            return RunResult(cmd, None, "", cancelled=True)
        master, slave = pty.openpty()
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=slave, stderr=slave,
                                    process_group=0, close_fds=True)
        except OSError as exc:
            os.close(master)
            log.error("could not start %s: %s", cmd[0], exc)
            return RunResult(cmd, None, f"could not start {cmd[0]}: {exc.strerror or exc}\n")
        finally:
            os.close(slave)

        def call(fn: Callable | None, *args: object) -> None:
            if fn is None:
                return
            try:
                fn(*args)
            except Exception:  # noqa: BLE001 - a display problem must never disturb the transfer
                log.exception("display callback failed; the transfer continues")

        output = bytearray()
        pending = bytearray()
        last_output = time.monotonic()
        stalled = cancelled = False
        seen_presses = len(guard.presses)
        watch = True  # False after an internal problem: then only wait for dfu-util to finish
        try:
            while True:
                ready, _, _ = select.select([master], [], [], 0.2)
                if ready:
                    try:
                        chunk = os.read(master, 4096)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        break
                    output += chunk
                    last_output = time.monotonic()
                elif proc.poll() is not None:
                    break
                else:
                    chunk = b""
                if not watch:
                    continue
                try:
                    if chunk and on_progress:
                        pending += chunk
                        *tokens, rest = re.split(rb"[\r\n]", bytes(pending))
                        pending = bytearray(rest)
                        for token in [*tokens, rest]:
                            match = _PROGRESS_RE.search(token.decode(errors="replace"))
                            if match:
                                call(on_progress, match.group(1), int(match.group(2)))
                    if not chunk and time.monotonic() - last_output > self.stall_timeout:
                        stalled = True
                        break
                    if len(guard.presses) > seen_presses:
                        seen_presses = len(guard.presses)
                        if guard.abort_requested():
                            cancelled = True
                            break
                        call(on_interrupt)
                except Exception:  # noqa: BLE001
                    log.exception("internal problem while watching the transfer; letting it finish")
                    watch = False
        finally:
            still_running = False
            try:
                if stalled or cancelled:
                    self._stop(proc)
                    try:
                        proc.wait(timeout=self.stop_wait)
                    except subprocess.TimeoutExpired:
                        still_running = not self._force_stop(proc)
                else:
                    proc.wait()
                while select.select([master], [], [], 0)[0]:
                    try:
                        late = os.read(master, 4096)
                    except OSError:
                        break
                    if not late:
                        break
                    output += late
            finally:
                os.close(master)
        text = output.decode(errors="replace").replace("\r\n", "\n")
        log.info("exit %s stalled=%s cancelled=%s still_running=%s output:\n%s",
                 proc.returncode, stalled, cancelled, still_running, text)
        return RunResult(cmd, proc.returncode, text, stalled=stalled, cancelled=cancelled,
                         still_running=still_running)

    def _stop(self, proc: subprocess.Popen) -> None:
        """Ask dfu-util to stop. Under sudo this user may not signal it, so sudo sends the signal."""
        try:
            proc.terminate()
            return
        except ProcessLookupError:
            return
        except PermissionError:
            log.info("not allowed to signal pid %s directly", proc.pid)
        if self.sudo:
            self._sudo_kill("-TERM", str(proc.pid))

    def _force_stop(self, proc: subprocess.Popen) -> bool:
        """Last resort after a stop request was ignored. Returns True when the process is gone."""
        try:
            proc.kill()
        except ProcessLookupError:
            return True
        except PermissionError:
            if self.sudo:
                # The whole group: killing only sudo would leave dfu-util running without it.
                self._sudo_kill("-KILL", "--", f"-{proc.pid}")
        try:
            proc.wait(timeout=self.kill_wait)
            return True
        except subprocess.TimeoutExpired:
            log.error("pid %s could not be stopped", proc.pid)
            return False

    @staticmethod
    def _sudo_kill(*args: str) -> None:
        try:
            done = subprocess.run(["sudo", "-n", "kill", *args], capture_output=True, text=True,
                                  timeout=10, stdin=subprocess.DEVNULL, check=False)
            log.info("sudo kill %s -> %s %s", args, done.returncode, done.stderr.strip())
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.error("sudo kill %s failed: %s", args, exc)

    def sudo_still_valid(self) -> bool:
        """True when sudo will run without asking again (credentials can expire at a prompt)."""
        if not self.sudo:
            return True
        try:
            return subprocess.run(["sudo", "-n", "-v"], check=False, capture_output=True,
                                  stdin=subprocess.DEVNULL, timeout=10).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

