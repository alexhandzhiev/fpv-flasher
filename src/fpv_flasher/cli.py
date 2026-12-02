"""Command-line interface."""

from __future__ import annotations

import functools
import io
import json
import logging
import sys
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich import box
from rich.console import Console, Group
from rich.markup import escape
from rich.panel import Panel
from rich.progress import BarColumn, Progress, SpinnerColumn, TaskID, TextColumn, TimeElapsedColumn
from rich.prompt import Confirm, Prompt
from rich.table import Table
from rich.text import Text

from . import __version__, guided, ops, serialize, system
from . import restore as restore_mod
from .api import FlashSession, open_env
from .devices import DFU, NORMAL, Candidate, Env
from .gate import Check, PreflightError, Status
from .jsonui import JsonUi
from .messages import GENERIC_DFU_INSTRUCTIONS, Rendered, UserError, render
from .model import CHECKLIST, Advice, FlashOptions, briefing
from .plan import PlanView
from .ui import Phase, ProgressEvent, Question, Ui

app = typer.Typer(
    add_completion=False,
    no_args_is_help=False,  # the callback shows the help itself, with the briefing under it
    help="Safely flash Betaflight firmware to a flight controller over USB DFU.",
)
console = Console(highlight=False)
log = logging.getLogger("fpv_flasher")

_STYLE = {"error": "red", "warning": "yellow", "info": "cyan"}
_STATUS_STYLE = {
    Status.PASS: "green", Status.WARN: "yellow", Status.FAIL: "bold red",
    Status.NOT_POSSIBLE: "yellow", Status.NOT_RUN: "dim",
}
_LEVEL_STYLE = {"good": "green", "warning": "yellow", "bad": "red"}

_PHASE_TEXT = {
    Phase.CHECKS: "Checking…",
    Phase.RESTARTING_TO_DFU: "Restarting the flight controller into DFU mode…",
    Phase.WAITING_FOR_DFU: "Waiting for the flight controller to appear in DFU mode…",
    Phase.DFU_CHECKS: "Checking the device in DFU mode…",
    Phase.WRITING: "Starting the write…",
    Phase.READING_BACK: "Reading the firmware back…",
    Phase.WAITING_FOR_RESTART: "Waiting for the flight controller to restart… (Ctrl-C skips the wait)",
    Phase.COMPARING_SETTINGS: "Comparing the settings with the backup… (the flight controller restarts once more)",
}


class Busy:
    """A spinner with a line of text and the time so far, for work whose length is not known.

    Only one live display can be on screen: anything else that prints or asks stops it
    first. Where the output is not a terminal (a pipe, a log) the text is printed once.
    """

    def __init__(self) -> None:
        self._live: Progress | None = None
        self._task: TaskID | None = None
        self.text = ""

    def start(self, text: str) -> None:
        self.stop()
        self.text = text
        if state["json"]:
            return
        if not console.is_terminal:
            console.print(text, markup=False)
            return
        self._live = Progress(SpinnerColumn(), TextColumn("{task.description}", markup=False),
                              TimeElapsedColumn(), console=console, transient=True)
        self._task = self._live.add_task(text, total=None)
        self._live.start()

    def update(self, text: str) -> None:
        if self._live is not None and self._task is not None:
            self._live.update(self._task, description=text)

    def stop(self) -> str:
        """Returns the text that was showing, so it can be started again."""
        text, self.text = self.text, ""
        if self._live is not None:
            self._live.stop()
            self._live = self._task = None
        return text


busy = Busy()

state: dict = {"verbose": False, "log": None, "json": False}


class RichUi:
    def __init__(self) -> None:
        self._progress: Progress | None = None
        self._tasks: dict[str, TaskID] = {}

    def briefing(self, items: list[Advice]) -> None:
        show_briefing(items)

    def phase(self, phase: Phase) -> None:
        self.progress_done()
        if phase in _PHASE_TEXT:
            busy.start(_PHASE_TEXT[phase])
        else:
            busy.stop()

    def check_started(self, stage: str, name: str) -> None:
        busy.update(f"Checking: {name}…")

    def check(self, check: Check) -> None:
        pass  # shown together, by report()

    def message(self, rendered: Rendered, level: str | None = None) -> None:
        busy.stop()
        self.progress_pause()
        show_message(rendered, level)

    def report(self, checks: list[Check]) -> None:
        busy.stop()
        table = Table(title="Preflight checks", title_justify="left", show_lines=False)
        table.add_column("Stage")
        table.add_column("Check")
        table.add_column("Result")
        table.add_column("Details", overflow="fold")
        for check in checks:
            stage = "Before DFU" if check.stage == "A" else "In DFU"
            table.add_row(stage, check.name, f"[{_STATUS_STYLE[check.status]}]{check.status.value}[/]",
                          escape(check.detail))
        console.print(table)

    def plan(self, view: PlanView) -> None:
        busy.stop()
        table = Table(title="Flash plan", title_justify="left", show_header=False)
        table.add_column(style="bold")
        table.add_column(overflow="fold")
        for key, value in view.rows():
            table.add_row(key, escape(value))
        console.print(table)
        console.print("Command that will run:")
        console.print(f"  {view.command_text}", style="dim", soft_wrap=True, markup=False)
        for warning in view.warnings:
            if isinstance(warning, Rendered):
                show_message(warning, "warning")
            else:
                console.print(f"[yellow]WARNING:[/] {escape(str(warning))}")

    # No more input (a closed terminal or the end of a pipe) is an answer of "no".
    def confirm(self, question: Question) -> bool:
        busy.stop()
        try:
            return Confirm.ask(question.text, console=console, default=False)
        except EOFError:
            return False

    def ask_text(self, question: Question) -> str | None:
        busy.stop()
        try:
            return Prompt.ask(question.text, console=console, default="")
        except EOFError:
            return None

    def choose_device(self, candidates: list[Candidate]) -> Candidate | None:
        was_showing = busy.stop()
        try:
            return self._choose(candidates)
        finally:
            if was_showing:
                busy.start(was_showing)

    def _choose(self, candidates: list[Candidate]) -> Candidate | None:
        console.print("More than one flight controller found. Which one?")
        for index, candidate in enumerate(candidates, start=1):
            console.print(f"  {index}. {candidate.describe()}", markup=False)
        if not console.is_interactive:
            return None
        try:
            answer = Prompt.ask("Number (or Enter to cancel)", console=console, default="")
        except EOFError:
            return None
        if answer.isdigit() and 1 <= int(answer) <= len(candidates):
            return candidates[int(answer) - 1]
        return None

    def progress(self, event: ProgressEvent) -> None:
        stage, percent = event.label, event.percent
        if self._progress is None:
            busy.stop()
            self._progress = Progress(TextColumn("{task.description:<12}"), BarColumn(),
                                      TextColumn("{task.percentage:>3.0f}%"), TimeElapsedColumn(),
                                      console=console)
            self._progress.start()
        if stage not in self._tasks:
            self._tasks[stage] = self._progress.add_task(stage, total=100)
        self._progress.update(self._tasks[stage], completed=percent)

    def progress_pause(self) -> None:
        if self._progress is not None:
            self._progress.refresh()

    def progress_done(self) -> None:
        if self._progress is not None:
            self._progress.stop()
            self._progress = None
            self._tasks = {}


def show_message(rendered: Rendered, level: str | None = None) -> None:
    """Show one catalogue message. Its own level (from its code) applies unless one is given."""
    style = _STYLE.get(level or rendered.level, "red")
    body = (f"[bold]{escape(rendered.what)}[/]\n[dim]Why:[/] {escape(rendered.why)}\n"
            f"[dim]What to do:[/] {escape(rendered.fix)}")
    console.print(Panel(body, border_style=style, title=rendered.code, title_align="right"))


_ADVICE_MARK = {"info": ("●", "cyan"), "warning": ("▲", "yellow"), "good": ("✔", "green")}


def show_briefing(items: list[Advice]) -> None:
    """The "before you start" card: what to have in order, then the way out if it goes wrong."""
    grid = Table.grid(padding=(0, 1))
    grid.add_column(width=1)
    grid.add_column(overflow="fold")
    reassuring = [item for item in items if item.level == "good"]
    for item in [item for item in items if item.level != "good"] + reassuring:
        mark, style = _ADVICE_MARK.get(item.level, _ADVICE_MARK["info"])
        if item is (reassuring[0] if reassuring else None):
            grid.add_row("", "")  # the way out stands apart from the things to do
        title_style = {"warning": "bold yellow", "good": "bold green"}.get(item.level, "bold")
        grid.add_row(Text(mark, style=style),
                     Text.assemble((item.title, title_style), "\n", (item.text, "" if item.level == "good" else "dim")))
    console.print(Panel(Group(grid), title="[bold]Before you start[/]", title_align="left",
                        subtitle=f"[dim]fpv-flasher {__version__}[/]", subtitle_align="right",
                        border_style="cyan", box=box.ROUNDED, padding=(1, 2)))


def guarded(fn):  # noqa: ANN001, ANN201
    """Turn every failure into an explained message; never show a traceback."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        try:
            try:
                return fn(*args, **kwargs)
            finally:
                busy.stop()
        except UserError as exc:
            log.info("user error %s", exc.code)
            if state["json"]:
                JsonUi().emit("error", serialize.error(exc))
                raise typer.Exit(1) from None
            if isinstance(exc, PreflightError):
                for detail in exc.details:
                    show_message(detail)
            show_message(exc.rendered)
            raise typer.Exit(1) from None
        except KeyboardInterrupt:
            if state["json"]:
                JsonUi().emit("stopped", {"text": "Stopped. No firmware was being written."})
            else:
                console.print("\nStopped. No firmware was being written.", style="yellow")
            raise typer.Exit(130) from None
        except typer.Exit:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("unexpected error")
            detail = f"{type(exc).__name__}: {exc}"
            if state["json"]:
                JsonUi().emit("error", serialize.error(
                    UserError("E_INTERNAL", detail=detail, log=state["log"] or "not available")))
                raise typer.Exit(2) from None
            try:
                if state["verbose"]:
                    console.print_exception()
                show_message(render("E_INTERNAL", detail=detail, log=state["log"] or "not available"))
            except Exception:  # noqa: BLE001 - last resort: plain text, no formatting at all
                console.print(render("E_INTERNAL", detail=detail, log=state["log"] or "not available").plain(),
                              markup=False)
            raise typer.Exit(2) from None

    return wrapper


def make_env() -> Env:
    env, state["log"] = open_env()
    log.info("fpv-flasher %s", __version__)
    return env


def make_ui() -> Ui:
    return JsonUi() if state["json"] else RichUi()


def finish_json(command: str, data: dict) -> None:
    """The last line of a command in --json mode."""
    JsonUi().emit("result", {"schema": serialize.SCHEMA, "command": command, **data})


@app.callback(invoke_without_command=True)
def main_options(
    ctx: typer.Context,
    verbose: Annotated[bool, typer.Option("--verbose", help="Show technical details for unexpected problems.")] = False,
    version: Annotated[bool, typer.Option("--version", help="Show the version and exit.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="For programs: print events as JSON, one per line, "
                                                         "and read answers to questions from standard input.")] = False,
) -> None:
    state["verbose"] = verbose
    state["json"] = as_json
    if version:
        console.print(f"fpv-flasher {__version__}")
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        if as_json or not _interactive():
            _show_help(ctx)
        else:
            _start_menu(ctx)
        raise typer.Exit()


_INSTALL_QUESTION = Question("install_rules", "Write these rules with sudo and reload udev?")


def _port_table(ports: list[ops.PortView]) -> Table:
    table = Table(title="Connected devices (not opened)", title_justify="left")
    for column in ("Kind", "USB port", "USB ID", "Serial", "Port", "Name", "Access for this user"):
        table.add_column(column, overflow="fold")
    for port in ports:
        kind = "[yellow]DFU[/]" if port.mode == DFU else "serial device"
        cells = (port.port_path, port.usb_id, port.serial, port.device, port.label)
        table.add_row(kind, *(escape(str(cell)) for cell in cells),
                      "[green]yes[/]" if port.accessible else "[red]no[/]")
    return table


def _device_table(candidates: list[Candidate]) -> Table:
    table = Table(title="Connected devices", title_justify="left")
    for column in ("Mode", "USB port", "USB ID", "Serial", "Port", "Board", "Firmware"):
        table.add_column(column, overflow="fold")
    for cand in candidates:
        usb, ident = cand.usb, cand.identity
        if cand.mode == DFU:
            mode = "[yellow]DFU[/]"
        elif ident:
            mode = "[green]NORMAL[/]"
        else:
            mode = "[dim]not a flight controller?[/]"
        cells = (
            cand.port_path,
            usb.usb_id if usb else (f"{cand.serial.vid}:{cand.serial.pid}" if cand.serial else ""),
            (usb.serial if usb else cand.serial.serial if cand.serial else "") or "",
            cand.serial.device if cand.serial else "",
            ident.board if ident else ("unknown in DFU mode" if cand.mode == DFU else ""),
            ident.firmware if ident else "",
        )
        table.add_row(mode, *(escape(str(cell)) for cell in cells))
    return table


@app.command()
@guarded
def detect(
    passive: Annotated[bool, typer.Option("--passive", help="Only list what is plugged in; do not open any device.")] = False,
) -> None:
    """List connected flight controllers, their mode, and what they report."""
    env = make_env()
    if passive:
        ports = ops.list_ports(env)
        if state["json"]:
            finish_json("detect", {"ports": [serialize.port(port) for port in ports]})
        elif not ports:
            raise UserError("E_NO_DEVICE")
        else:
            console.print(_port_table(ports))
            console.print("Nothing was opened, so serial devices are not identified. "
                          "Run `fpv-flasher detect` to ask them what they are.")
        return
    busy.start("Looking for flight controllers…")
    views = ops.list_devices(env)
    busy.stop()
    if state["json"]:
        finish_json("detect", {"devices": [serialize.device(view) for view in views]})
        return
    if not views:
        raise UserError("E_NO_DEVICE")
    console.print(_device_table([view.candidate for view in views]))
    esc = lambda value: escape(str(value or "?"))  # noqa: E731
    for view in views:
        cand, profile = view.candidate, view.profile
        if cand.problem:
            show_message(cand.problem.rendered, "warning")
        if cand.identity:
            ident = cand.identity
            console.print(f"[bold]{esc(ident.board)}[/]: target {esc(ident.target_name)}, manufacturer "
                          f"{esc(ident.manufacturer)}, MSP API {esc(ident.api)}, built {esc(ident.build_date)} "
                          f"(revision {esc(ident.git_revision)})")
            if profile:
                console.print(f"Profile: {profile.name or profile.board}", markup=False)
                for note in profile.notes:
                    console.print(f"  note: {note}", style="dim", markup=False)
        if view.dfu_access is False:
            show_message(render("E_NO_ACCESS_DFU"), "warning")


@app.command()
@guarded
def backup(
    dump: Annotated[bool, typer.Option("--dump", help="Also save the full `dump` output.")] = False,
    port_path: Annotated[Optional[str], typer.Option(help="USB port of the flight controller (see `detect`).")] = None,
) -> None:
    """Save the flight controller's settings (version, diff all). Restarts the flight controller."""
    env = make_env()
    busy.start("Saving the flight controller's settings…")
    saved = ops.take_backup(env, port_path, dump, make_ui().choose_device)
    busy.stop()
    if state["json"]:
        finish_json("backup", serialize.backup(saved))
        return
    console.print(f"[green]Backup saved and verified:[/] {escape(str(saved.directory))}")
    for name in saved.files:
        console.print(f"  {name}", markup=False)
    console.print("The flight controller is restarting (leaving its command line always restarts it).")


_RESTORE_QUESTION = Question("confirm_restore", "Put the backup's settings back on the flight controller?")
_KEEP_REST_QUESTION = Question("restore_keep_rest", "Store the lines that were accepted anyway?")
_LINES_SHOWN = 12


def _show_lines(title: str, lines: list[str], style: str) -> None:
    if not lines:
        return
    console.print(f"{title} ({len(lines)}):", style=style)
    for line in lines[:_LINES_SHOWN]:
        console.print(f"  {line}", markup=False)
    if len(lines) > _LINES_SHOWN:
        console.print(f"  … and {len(lines) - _LINES_SHOWN} more", style="dim")


def _pick_backup(offered: list[restore_mod.SavedBackup]) -> restore_mod.SavedBackup | None:
    """Which backup to restore. Asked on a terminal when there are several."""
    default = ops.default_backup(offered)
    if state["json"] or not console.is_interactive or len(offered) == 1:
        return default
    busy.stop()
    shown = offered[:_LINES_SHOWN]
    if default not in shown:
        shown = [default, *shown[:-1]]
    table = Table(title=f"Backups made from {shown[0].board}", title_justify="left")
    for column in ("#", "Taken", "Firmware then", "Folder", ""):
        table.add_column(column, overflow="fold")
    for number, saved in enumerate(shown, 1):
        table.add_row(str(number), saved.created.replace("_", " "), saved.firmware, str(saved.directory),
                      "saved by an earlier restore" if saved.before_restore else "")
    console.print(table)
    usual = shown.index(default) + 1
    while True:
        try:
            answer = Prompt.ask(f"Which backup? (1-{len(shown)}, q to quit)", console=console,
                                default=str(usual)).strip().lower()
        except EOFError:
            return None
        if answer in ("q", "quit", "exit"):
            return None
        if answer.isdigit() and 1 <= int(answer) <= len(shown):
            return shown[int(answer) - 1]
        console.print(f"Type a number from 1 to {len(shown)}, or q.", style="yellow")


def _show_preview(preview: restore_mod.Preview) -> None:
    saved = preview.backup
    console.print(f"Backup: {saved.directory} (taken {saved.created.replace('_', ' ')}, {saved.firmware})",
                  markup=False)
    console.print(f"Flight controller: {preview.board}, {preview.firmware_now}", markup=False)
    console.print(f"The settings as they are now were saved first: {preview.safety_backup}", markup=False)
    _show_lines("In the backup, not set now: will be set", preview.missing, "bold")
    _show_lines("Set now, not in the backup: will be reset if the backup starts from the defaults",
                preview.extra, "bold")
    if preview.other_firmware:
        console.print(f"The backup was made with {saved.firmware}; the flight controller now runs "
                      f"{preview.firmware_now}. Between versions settings are renamed and removed. Lines this "
                      "firmware does not accept are listed, and nothing is stored without asking you.", style="yellow")
    if preview.other_unit:
        console.print("The backup was made from another flight controller of the same board. Its calibration "
                      "and other values measured on that one come with it.", style="yellow")


def _show_rejected(rejected: list[restore_mod.Rejected]) -> None:
    if not rejected:
        return
    console.print(f"The flight controller did not accept {len(rejected)} "
                  f"line{'s' if len(rejected) != 1 else ''}:", style="yellow")
    for item in rejected[:_LINES_SHOWN]:
        console.print(f"  {item.line}\n    answer: {item.answer}", markup=False)
    if len(rejected) > _LINES_SHOWN:
        console.print(f"  … and {len(rejected) - _LINES_SHOWN} more", style="dim")


# State of a restore -> the program's exit code.
_RESTORE_EXIT = {restore_mod.RESTORED: 0, restore_mod.ALREADY: 0, restore_mod.DIFFERS: 3,
                 restore_mod.UNVERIFIED: 3, restore_mod.CANCELLED: 1, restore_mod.NOT_SAVED: 1}


@app.command()
@guarded
def restore(
    backup_dir: Annotated[Optional[Path], typer.Option("--backup", help="The backup folder to restore. "
                          "Default: chosen from the backups made from this board.")] = None,
    port_path: Annotated[Optional[str], typer.Option(help="USB port of the flight controller (see `detect`).")] = None,
) -> None:
    """Put the settings from a backup back on the flight controller. Shows what would change and asks first."""
    env, ui = make_env(), make_ui()

    def confirm(preview: restore_mod.Preview) -> bool:
        busy.stop()
        if state["json"]:
            JsonUi().emit("restore_preview", {
                "backup": str(preview.backup.directory), "backup_taken": preview.backup.created,
                "backup_firmware": preview.backup.firmware, "board": preview.board,
                "firmware": preview.firmware_now, "saved_first": str(preview.safety_backup),
                "missing": preview.missing, "extra": preview.extra, "lines": preview.total,
                "other_firmware": preview.other_firmware, "other_unit": preview.other_unit})
        else:
            _show_preview(preview)
        return ui.confirm(_RESTORE_QUESTION)

    def keep_rest(rejected: list[restore_mod.Rejected]) -> bool:
        busy.stop()
        if state["json"]:
            JsonUi().emit("restore_rejected", {"rejected": [{"line": item.line, "answer": item.answer}
                                                            for item in rejected]})
        else:
            _show_rejected(rejected)
        return ui.confirm(_KEEP_REST_QUESTION)

    def progress(done: int, total: int) -> None:
        text = f"Putting the settings back… line {done} of {total}"
        if busy.text:
            busy.update(text)
        elif done == 1:
            busy.start(text)

    busy.start("Looking for the flight controller…")
    result = ops.restore_settings(env, port_path, ui.choose_device, backup_dir, _pick_backup, confirm, keep_rest,
                                  progress, lambda text: busy.start(text) if text else busy.stop())
    busy.stop()
    code = _RESTORE_EXIT[result.state]
    if state["json"]:
        finish_json("restore", {
            "state": result.state, "backup": str(result.backup.directory) if result.backup else None,
            "saved_first": str(result.safety_backup) if result.safety_backup else None, "lines_sent": result.sent,
            "rejected": [{"line": item.line, "answer": item.answer} for item in result.rejected],
            "detail": result.detail, "read_back": str(result.after_file) if result.after_file else None})
        raise typer.Exit(code)
    if result.state == restore_mod.CANCELLED:
        console.print("Nothing was changed on the flight controller.", style="yellow")
    elif result.state == restore_mod.ALREADY:
        console.print("[green]The settings are already the same as in the backup.[/] Nothing was changed.")
    elif result.state == restore_mod.NOT_SAVED:
        console.print("Nothing was stored. The flight controller restarts with the settings it had.", style="yellow")
    elif result.state == restore_mod.RESTORED:
        console.print(f"[green]Settings restored and read back:[/] all {result.sent} lines of the backup were "
                      "sent, and the flight controller now reports the same settings as the backup.")
    elif result.state == restore_mod.DIFFERS:
        console.print("The settings were stored, but they are not all as in the backup.", style="yellow")
        _show_rejected(result.rejected)
        console.print(result.detail, markup=False)
        if result.after_file:
            console.print(f"What the flight controller reports now: {result.after_file}", markup=False)
    else:
        console.print("The settings were sent and stored, but they could not be read back to check them. "
                      "Run `fpv-flasher restore` again: it says whether anything still differs.", style="yellow")
    if result.safety_backup is not None and result.state not in (restore_mod.CANCELLED, restore_mod.ALREADY,
                                                                 restore_mod.NOT_SAVED):
        console.print(f"The settings from before are in {result.safety_backup}. To go back to them: "
                      f"fpv-flasher restore --backup {result.safety_backup}", markup=False)
    if result.safety_backup is not None:
        console.print("The flight controller restarted (leaving its command line always restarts it). "
                      "Check everything in the Betaflight app before flying.")
    if code:
        raise typer.Exit(code)


firmware_app = typer.Typer(no_args_is_help=True,
                           help="See which firmware exists for your board, and download it.")
app.add_typer(firmware_app, name="firmware")

_BOARD_HELP = "Board name, instead of asking the connected flight controller."
_OPTION_HELP = ("A feature to build in, as the build service names it (for example USE_SERIALRX_CRSF). "
                "Repeat for several. Default: the features the flight controller has now.")
_SOURCE_TEXT = {"device": "the same as on the flight controller now", "defaults": "the build service's standard set",
                "given": "as you named them"}


def _show_options(options: tuple[str, ...], source: str, notes) -> None:  # noqa: ANN001
    console.print(f"Features ({_SOURCE_TEXT.get(source, source)}): ", style="bold", end="")
    console.print(", ".join(options) or "none", markup=False, soft_wrap=True)
    for note in notes:
        show_message(note)


@firmware_app.command("list")
@guarded
def firmware_list(
    board: Annotated[Optional[str], typer.Option(help=_BOARD_HELP)] = None,
    port_path: Annotated[Optional[str], typer.Option(help="USB port of the flight controller (see `detect`).")] = None,
) -> None:
    """List the firmware releases available for the connected flight controller's board."""
    env = make_env()
    busy.start("Looking up firmware for this board…")
    offer = ops.firmware_offer(env, port_path, make_ui().choose_device, board)
    busy.stop()
    if state["json"]:
        finish_json("firmware list", serialize.firmware_offer(offer))
        return
    table = Table(title=f"{offer.family} firmware for {offer.board}", title_justify="left")
    for column in ("Release", "Kind", "Date", ""):
        table.add_column(column)
    newest = next((r.name for r in offer.releases if r.stable and not r.withdrawn), None)
    for item in offer.releases:
        notes = [text for flag, text in ((item.name == offer.installed, "[green]installed now[/]"),
                                         (item.name == newest, "[cyan]latest stable[/]"),
                                         (item.withdrawn, "[red]withdrawn[/]")) if flag]
        table.add_row(escape(item.name), escape(item.kind), escape(item.date.split(" ")[0]), ", ".join(notes),
                      style=None if item.stable and not item.withdrawn else "dim")
    console.print(table)
    if offer.installed and all(item.name != offer.installed for item in offer.releases):
        console.print(f"Installed now: {offer.installed} (not one of the listed releases)", markup=False)
    _show_options(offer.options, offer.options_source, offer.notes)
    console.print("To flash one:    fpv-flasher flash --release <release>   (or --release latest)")
    console.print("To only get it:  fpv-flasher firmware download --release <release>")


def _download(env: Env, port_path: str | None, release: str, board: str | None,
              option: list[str] | None) -> ops.catalog.Download:
    busy.start("Looking up firmware for this board…")
    try:
        return ops.download_firmware(env, port_path, make_ui().choose_device, release, board,
                                     tuple(option or ()), busy.update if not state["json"] else None)
    finally:
        busy.stop()


def _show_download(got: ops.catalog.Download, with_notes: bool = True) -> None:
    console.print(f"[green]Firmware ready:[/] {escape(got.release)} for {escape(got.board)}"
                  + (" (already downloaded)" if got.reused else ""))
    console.print(f"  File:     {got.path}", markup=False, soft_wrap=True)
    console.print(f"  Checksum: sha256 {got.sha256[:16]}… "
                  + ("(matches the build service's)" if got.verified else "(the build service published none to compare)"),
                  markup=False)
    _show_options(got.options, got.options_source, got.notes if with_notes else ())


@firmware_app.command("download")
@guarded
def firmware_download(
    release: Annotated[str, typer.Option(help="Which release; `latest` is the newest stable one.")] = "latest",
    board: Annotated[Optional[str], typer.Option(help=_BOARD_HELP)] = None,
    option: Annotated[Optional[list[str]], typer.Option(help=_OPTION_HELP)] = None,
    port_path: Annotated[Optional[str], typer.Option(help="USB port of the flight controller (see `detect`).")] = None,
) -> None:
    """Download a firmware release for the connected flight controller's board. Flashes nothing."""
    env = make_env()
    got = _download(env, port_path, release, board, option)
    if state["json"]:
        finish_json("firmware download", serialize.download(got))
        return
    _show_download(got)
    console.print(f"To flash it: fpv-flasher flash --file {got.path}", markup=False, soft_wrap=True)


def _parse_address(text: str | None) -> int | None:
    if text is None:
        return None
    try:
        value = int(text, 0)
    except ValueError:
        raise UserError("E_BAD_ADDRESS", address=text) from None
    if value < 0:
        raise UserError("E_BAD_ADDRESS", address=text)
    return value


def _show_result(result) -> None:  # noqa: ANN001
    """The verdict of a flash, what was established, and the checklist."""
    outcome = result.outcome
    style = _LEVEL_STYLE[outcome.level]
    if outcome.exit_code == 0 and not outcome.needs_checklist:  # a passed dry run
        console.print(f"[{style}]{escape(outcome.summary)}[/]")
        return
    console.print()
    console.print(Panel(f"[bold]{outcome.value}[/]\n{escape(outcome.summary)}", border_style=style,
                        title="Result", title_align="left"))
    if result.lines:
        table = Table(show_header=False, box=None)
        table.add_column(style="bold")
        table.add_column(overflow="fold")
        for key, value in result.lines:
            table.add_row(key, escape(value))
        console.print(table)
    for message in result.messages:
        show_message(message)
    if outcome.needs_checklist:
        console.print("\n[bold]Before you fly, check each of these (a successful flash does not mean flight-ready):[/]")
        for item in CHECKLIST:
            console.print(f"  [ ] {item}")
    if state["log"]:
        console.print(f"\nLog: {state['log']}", style="dim", markup=False)


@app.command()
@guarded
def flash(
    file: Annotated[Optional[Path], typer.Option("--file", "-f", help="Firmware file (.hex or .bin).")] = None,
    release: Annotated[Optional[str], typer.Option(help="Instead of --file: download this release for the connected "
                                                        "board (`latest` is the newest stable one).")] = None,
    option: Annotated[Optional[list[str]], typer.Option(help="With --release. " + _OPTION_HELP)] = None,
    board: Annotated[Optional[str], typer.Option(help="With --release. " + _BOARD_HELP)] = None,
    other_board: Annotated[bool, typer.Option("--other-board", help="Allow firmware for a board other than the one the flight controller reports. Usually loses the gyro.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Run the preflight checks only. Writes nothing to the device.")] = False,
    full_erase: Annotated[bool, typer.Option("--full-erase", help="Erase the whole chip, including settings.")] = False,
    address: Annotated[Optional[str], typer.Option(help="Where to write a .bin file. Normally detected.")] = None,
    sudo: Annotated[bool, typer.Option("--sudo", help="Run dfu-util (only) with sudo.")] = False,
    readback: Annotated[bool, typer.Option("--readback", help="EXPERIMENTAL: read the firmware back and compare before restarting.")] = False,
    dump: Annotated[bool, typer.Option("--dump", help="Include the full `dump` in the backup.")] = False,
    port_path: Annotated[Optional[str], typer.Option(help="USB port of the flight controller (see `detect`).")] = None,
) -> None:
    """Flash a firmware file, or a release downloaded for the board. Checks everything first and asks before writing."""
    if (file is None) == (release is None):
        raise UserError("E_FILE_OR_RELEASE", detail="Both --file and --release were given; only one can be flashed."
                        if file is not None else "Neither --file nor --release was given.")
    if (option or board) and release is None:
        raise UserError("E_FILE_OR_RELEASE", detail="--option and --board only apply to a download, so they need --release.")
    env = make_env()
    ui = make_ui()
    _first_run(env)
    if release is not None:
        got = _download(env, port_path, release, board, option)
        if state["json"]:
            JsonUi().emit("download", serialize.download(got))
        else:
            _show_download(got, with_notes=False)  # they are shown among the checks that follow
        file, port_path = got.path, port_path or got.port_path or None
    opts = FlashOptions(file=file.expanduser(), dry_run=dry_run, full_erase=full_erase,
                        address=_parse_address(address), sudo=sudo, readback=readback,
                        port_path=port_path, with_dump=dump, other_board=other_board,
                        source=got.source if release is not None else "",
                        notices=got.notes if release is not None else ())
    try:
        result = FlashSession(env, opts, ui).run()
    finally:
        ui.progress_done()
    if state["json"]:
        finish_json("flash", {**serialize.flash_result(result), "log": str(state["log"] or "")})
        if result.outcome.exit_code:
            raise typer.Exit(result.outcome.exit_code)
        return
    _show_result(result)
    if result.outcome.exit_code:
        raise typer.Exit(result.outcome.exit_code)


# --- setting up this computer ------------------------------------------------------------------
_SETUP_STYLE = {ops.OK: ("✔", "green"), ops.TODO: ("○", "yellow"), ops.RELOGIN: ("!", "yellow"),
                ops.LATER: ("?", "yellow"),
                ops.CANNOT: ("✘", "bold red")}
_SETUP_QUESTION = Question("setup", "Set this computer up now? It uses sudo and asks for your password once.")


def _show_setup(report: ops.SetupReport) -> None:
    table = Table(title="This computer", title_justify="left", show_header=False, box=None, padding=(0, 1))
    table.add_column()
    table.add_column()
    table.add_column(overflow="fold")
    for item in report.items:
        sign, style = _SETUP_STYLE[item.state]
        table.add_row(f"[{style}]{sign}[/]", escape(item.title), f"[dim]{escape(item.detail)}[/]")
    console.print(table)
    commands = [" ".join(command) for item in report.todo for command in item.commands]
    rules = [rule for item in report.todo for rule in item.rules]
    if commands or rules:
        console.print("\nWhat would be done, as administrator:")
        for command in commands:
            console.print(f"  sudo {command}", style="dim", markup=False, soft_wrap=True)
        for rule in rules:
            console.print(f"  add to {system.UDEV_RULE_FILE}: {rule}", style="dim", markup=False, soft_wrap=True)


def _run_setup(env: Env, report: ops.SetupReport) -> None:
    """Do it, and say what is left for the user."""
    after = ops.apply_setup(env, report)
    console.print()
    _show_setup(after)
    if after.todo:
        console.print("Some of it is still to do: run `fpv-flasher setup` again.", style="yellow")
    else:
        console.print("[green]This computer is set up.[/]")
    if after.relogin:
        console.print("Log out and in again (or restart) for the new group to count.", style="yellow")
    if any(item.rules for item in report.todo):
        console.print("Unplug and reconnect the flight controller for the new access rules to apply.")


def _first_run(env: Env) -> None:
    """Once per user, before the first command that needs the flight controller: offer to set
    the computer up. Asked once; `fpv-flasher setup` does the same at any time."""
    marker = env.settings.state_dir / "setup-offered"
    if state["json"] or marker.exists():
        return
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("The first-run setup was offered.\n")
    except OSError:
        return  # asking every time would be worse than not asking
    busy.start("First run: looking at this computer…")
    try:
        report = ops.setup_report(env)
    finally:
        busy.stop()
    if not report.todo:
        return
    console.print("[bold]First run:[/] this computer is not fully set up for flashing yet.")
    _show_setup(report)
    if RichUi().confirm(_SETUP_QUESTION):
        _run_setup(env, report)
    else:
        console.print("Nothing was changed. You can do it later with: fpv-flasher setup")
    console.print()


@app.command()
@guarded
def setup(
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do it without asking first.")] = False,
) -> None:
    """Set this computer up for flashing in one go: tools and access to the drone."""
    env = make_env()
    busy.start("Looking at this computer…")
    report = ops.setup_report(env)
    busy.stop()
    if state["json"]:
        done = bool(report.todo) and (yes or make_ui().confirm(_SETUP_QUESTION))
        if done:
            report = ops.apply_setup(env, report)
        finish_json("setup", {"applied": done, "relogin": report.relogin, "items": [
            {"key": item.key, "title": item.title, "state": item.state, "detail": item.detail}
            for item in report.items]})
        return
    _show_setup(report)
    for item in report.items:
        if item.state == ops.CANNOT:
            console.print(f"[red]By hand:[/] {escape(item.detail)}")
    if not report.todo:
        console.print("[green]Nothing to do: this computer is set up.[/]" if not report.relogin
                      else "Log out and in again (or restart) for the new group to count.")
        return
    if not yes and not RichUi().confirm(_SETUP_QUESTION):
        console.print("Nothing was changed.")
        return
    _run_setup(env, report)


# --- one step at a time: the wizard and the manual menu --------------------------------------
_MARKS = {guided.TODO: ("○", "dim"), guided.DONE: ("✔", "green"), guided.ATTENTION: ("!", "yellow"),
          guided.FAILED: ("✘", "bold red"), guided.NOT_NEEDED: ("–", "dim")}


def _show_steps(guide: guided.Guide, current: str = "") -> None:
    table = Table(title="Steps", title_justify="left", show_header=False, box=None, padding=(0, 1))
    table.add_column(justify="right")
    table.add_column()
    table.add_column()
    table.add_column(overflow="fold")
    for number, step in enumerate(guided.STEPS, 1):
        mark = guide.marks[step.key]
        sign, style = _MARKS[mark.status]
        title = f"[bold]{escape(step.title)}[/]" if step.key == current else escape(step.title)
        table.add_row(f"[{style}]{sign}[/]", f"{number}.", title, f"[dim]{escape(mark.note)}[/]")
    console.print()
    console.print(table)


def _ask(text: str) -> bool:
    busy.stop()
    try:
        return Confirm.ask(text, console=console, default=False)
    except EOFError:
        return False


def _do_step(guide: guided.Guide, ui: Ui, step: guided.Step) -> bool:
    """Run one step and show how it went. False when it failed; the reason is shown."""
    if step.key in ("find", "firmware"):
        busy.start("Looking for the flight controller…" if step.key == "find"
                   else "Looking up firmware for this board…")
    try:
        guide.run(step.key)
    except UserError as exc:
        busy.stop()
        ui.progress_done()
        log.info("step %s failed: %s", step.key, exc.code)
        if isinstance(exc, PreflightError):
            for detail in exc.details:
                show_message(detail)
        show_message(exc.rendered)
        return False
    finally:
        busy.stop()
        ui.progress_done()
    if step.key == "firmware" and guide.download is not None:
        _show_download(guide.download)
    sign, style = _MARKS[guide.status(step.key)]
    console.print(f"[{style}]{sign} {escape(step.title)}[/]  {escape(guide.marks[step.key].note)}")
    return True


def _confirm_step(guide: guided.Guide, step: guided.Step, number: int) -> bool:
    console.print(f"\n[bold]Step {number} of {len(guided.STEPS)}: {escape(step.title)}[/]  "
                  f"[dim]({escape(step.touches)})[/]")
    if step.key == "write":
        return True  # the word that has to be typed is the confirmation
    return _ask(guide.question(step.key))


def _wizard(guide: guided.Guide, ui: Ui) -> None:
    keys = [step.key for step in guided.STEPS]
    while not guide.finished:
        step = guide.next_step()
        if step is None:
            break
        _show_steps(guide, step.key)
        if not _confirm_step(guide, step, keys.index(step.key) + 1):
            break
        done = _do_step(guide, ui, step)
        if step.key == "write" and not guide.finished:
            break  # the word was not typed
        if not done and not _ask("Try this step again?"):
            break


def _manual(guide: guided.Guide, ui: Ui) -> None:
    count = len(guided.STEPS)
    while not guide.finished:
        _show_steps(guide)
        busy.stop()
        try:
            answer = Prompt.ask(f"Which step? (1-{count}, q to quit)", console=console, default="q").strip().lower()
        except EOFError:
            break
        if answer in ("q", "quit", "exit", ""):
            break
        if not answer.isdigit() or not 1 <= int(answer) <= count:
            console.print(f"Type a number from 1 to {count}, or q.", style="yellow")
            continue
        step = guided.STEPS[int(answer) - 1]
        reason = guide.blocked(step.key)
        if reason:
            console.print(f"[yellow]{escape(step.title)}: not now.[/] {escape(reason)}")
            continue
        if _confirm_step(guide, step, int(answer)):
            _do_step(guide, ui, step)


def _guided(manual: bool, file: Optional[Path], release: Optional[str], option: Optional[list[str]],
            board: Optional[str], opts: FlashOptions) -> None:
    if state["json"]:
        raise UserError("E_NEEDS_TERMINAL")
    if file is not None and (release is not None or option or board):
        raise UserError("E_FILE_OR_RELEASE", detail="--release, --option and --board only apply to a download, "
                                                    "so they cannot be combined with --file.")
    env, ui = make_env(), make_ui()
    _first_run(env)
    with guided.Guide(env, ui, ui.choose_device, opts, file=file, release=release, board=board,
                      options=tuple(option or ()), on_status=busy.update) as guide:
        try:
            (_manual if manual else _wizard)(guide, ui)
        except KeyboardInterrupt:
            busy.stop()
            ui.progress_done()
            note = guide.leaving_note()
            guide.close()
            console.print(f"\nStopped. {note}", style="yellow")
            raise typer.Exit(130) from None
        result, note = guide.result, guide.leaving_note()
        _show_steps(guide)
    if guide.finished:
        _show_result(result)
        if result.outcome.exit_code:
            raise typer.Exit(result.outcome.exit_code)
        return
    console.print(f"\nStopped before the firmware was written. {note}", style="yellow")
    raise typer.Exit(1)


_FILE_HELP = "Your own firmware file (.hex or .bin). Without it, a release is downloaded for the board."
_RELEASE_HELP = "The release to download when no --file is given. Default: the newest stable one."


@app.command()
@guarded
def wizard(
    file: Annotated[Optional[Path], typer.Option("--file", "-f", help=_FILE_HELP)] = None,
    release: Annotated[Optional[str], typer.Option(help=_RELEASE_HELP)] = None,
    option: Annotated[Optional[list[str]], typer.Option(help=_OPTION_HELP)] = None,
    board: Annotated[Optional[str], typer.Option(help=_BOARD_HELP)] = None,
    other_board: Annotated[bool, typer.Option("--other-board", help="Allow firmware for a board other than the one the flight controller reports. Usually loses the gyro.")] = False,
    full_erase: Annotated[bool, typer.Option("--full-erase", help="Erase the whole chip, including settings.")] = False,
    address: Annotated[Optional[str], typer.Option(help="Where to write a .bin file. Normally detected.")] = None,
    sudo: Annotated[bool, typer.Option("--sudo", help="Run dfu-util (only) with sudo.")] = False,
    readback: Annotated[bool, typer.Option("--readback", help="EXPERIMENTAL: read the firmware back and compare before restarting.")] = False,
    dump: Annotated[bool, typer.Option("--dump", help="Include the full `dump` in the backup.")] = False,
    port_path: Annotated[Optional[str], typer.Option(help="USB port of the flight controller (see `detect`).")] = None,
) -> None:
    """Flash step by step: each step is asked for (y/n), done, ticked, and followed by the next."""
    _guided(False, file, release, option, board, FlashOptions(
        file=Path(), full_erase=full_erase, address=_parse_address(address), sudo=sudo, readback=readback,
        port_path=port_path, with_dump=dump, other_board=other_board))


@app.command()
@guarded
def manual(
    file: Annotated[Optional[Path], typer.Option("--file", "-f", help=_FILE_HELP)] = None,
    release: Annotated[Optional[str], typer.Option(help=_RELEASE_HELP)] = None,
    option: Annotated[Optional[list[str]], typer.Option(help=_OPTION_HELP)] = None,
    board: Annotated[Optional[str], typer.Option(help=_BOARD_HELP)] = None,
    other_board: Annotated[bool, typer.Option("--other-board", help="Allow firmware for a board other than the one the flight controller reports. Usually loses the gyro.")] = False,
    full_erase: Annotated[bool, typer.Option("--full-erase", help="Erase the whole chip, including settings.")] = False,
    address: Annotated[Optional[str], typer.Option(help="Where to write a .bin file. Normally detected.")] = None,
    sudo: Annotated[bool, typer.Option("--sudo", help="Run dfu-util (only) with sudo.")] = False,
    readback: Annotated[bool, typer.Option("--readback", help="EXPERIMENTAL: read the firmware back and compare before restarting.")] = False,
    dump: Annotated[bool, typer.Option("--dump", help="Include the full `dump` in the backup.")] = False,
    port_path: Annotated[Optional[str], typer.Option(help="USB port of the flight controller (see `detect`).")] = None,
) -> None:
    """The same steps as `wizard`, but you pick which one to do. A step that rests on an earlier one says so."""
    _guided(True, file, release, option, board, FlashOptions(
        file=Path(), full_erase=full_erase, address=_parse_address(address), sudo=sudo, readback=readback,
        port_path=port_path, with_dump=dump, other_board=other_board))


@app.command()
@guarded
def verify(
    port_path: Annotated[Optional[str], typer.Option(help="USB port of the flight controller (see `detect`).")] = None,
) -> None:
    """Show what the flight controller reports now and compare it with the last flash."""
    env = make_env()
    busy.start("Asking the flight controller what it is running…")
    report = ops.verify(env, port_path, make_ui().choose_device)
    busy.stop()
    ident, record = report.candidate.identity, report.record
    if state["json"]:
        finish_json("verify", serialize.verify_report(report))
        if not report.ok:
            raise typer.Exit(1)
        return
    if ident:
        console.print(f"Flight controller: [bold]{escape(ident.board)}[/]")
        console.print(f"Firmware:          [bold]{escape(ident.firmware)}[/] "
                      f"(built {escape(ident.build_date or '?')}, revision {escape(ident.git_revision or '?')})")
    if record:
        console.print(f"Last flash:        {record.get('file', '?')} ({record.get('status', '?')}, "
                      f"{record.get('time', 'time unknown')})", markup=False)
    for message in report.messages:
        show_message(message)
    if report.version_ok:
        console.print(f"[green]Version matches the last flashed file ({escape(report.expected_version)}).[/]")
    elif record and report.version_ok is None:
        console.print("The last flashed file did not name a version, so there is nothing to compare.")
    if ident and record:
        console.print("This confirms the firmware only. Settings and sensors still need the pre-flight checklist.")
    if not report.ok:
        raise typer.Exit(1)


@app.command()
@guarded
def history(
    limit: Annotated[int, typer.Option("--limit", "-n", help="How many of the most recent flashes to show.")] = 10,
) -> None:
    """List the flashes this computer has done, most recent last."""
    entries = ops.history(make_env(), limit)
    if state["json"]:
        finish_json("history", {"flashes": entries})
        return
    if not entries:
        console.print("No flashes have been recorded on this computer yet.")
        return
    table = Table(title="Flash history", title_justify="left")
    for column in ("When", "Result", "Board", "Before", "After", "File", "Backup"):
        table.add_column(column, overflow="fold")
    for entry in entries:
        cells = (entry.get("time"), entry.get("status"), entry.get("board_after") or entry.get("board_before"),
                 entry.get("firmware_before"), entry.get("firmware_after"),
                 Path(str(entry.get("file") or "")).name, entry.get("backup"))
        table.add_row(*(escape(str(cell or "")) for cell in cells))
    console.print(table)


@app.command()
@guarded
def permissions(
    install: Annotated[bool, typer.Option("--install", help="Install the suggested udev rules (asks first; uses sudo).")] = False,
) -> None:
    """Check access to connected flight controllers and explain how to fix it."""
    env = make_env()
    busy.start("Checking access to connected devices…")
    report = ops.access_report(env)
    busy.stop()
    if state["json"]:
        installed = False
        if install and report.missing_rules and make_ui().confirm(_INSTALL_QUESTION):
            ops.install_rules(env, report.missing_rules)
            installed = True
        finish_json("permissions", {**serialize.access_report(report), "installed": installed})
        return
    kinds = {"dfu": "DFU", "flight controller": "Flight controller",
             "other serial": "Other serial device (no rule offered)"}
    table = Table(title="Device access", title_justify="left")
    for column in ("Device", "USB port", "USB ID", "Access for this user"):
        table.add_column(column, overflow="fold")
    for row in report.rows:
        access = ("[green]yes[/]" if row.accessible else "[red]no[/]") + (escape(f" ({row.note})") if row.note else "")
        table.add_row(escape(f"{kinds[row.kind]}: {row.label}"), row.port_path, row.usb_id, access)
    console.print(table)
    console.print(f"Your groups: {', '.join(report.groups)}", markup=False)
    if report.modemmanager:
        show_message(render("W_MODEMMANAGER"))
    if not report.missing_rules:
        console.print("[green]The fpv-flasher udev rules already cover the connected devices.[/]")
        return
    console.print("\nRules that give the logged-in user access to the connected device(s)")
    console.print(f"(would be written to {report.rule_file}):")
    for rule in report.missing_rules:
        console.print(f"  {rule}", style="dim", soft_wrap=True, markup=False)
    console.print("These are built from the devices connected right now. A flight controller uses a different "
                  "USB identity in DFU mode, so run this once in each mode.")
    if not install:
        console.print("To install them: fpv-flasher permissions --install   (or flash with --sudo instead)")
        return
    if not RichUi().confirm(_INSTALL_QUESTION):
        console.print("Nothing was changed.")
        return
    ops.install_rules(env, report.missing_rules)
    console.print("[green]Rules installed.[/] Unplug and reconnect the flight controller for them to take effect.")


@app.command()
@guarded
def diagnose(
    output: Annotated[Optional[Path], typer.Option("--output", "-o", help="Also save the report to this file.")] = None,
) -> None:
    """Report on the system, tools, devices and permissions."""
    env = make_env()
    if state["json"]:
        data = {"system": system.diagnostics(env.settings),
                "devices": [serialize.device(view) for view in ops.list_devices(env)]}
        if output:
            _save_report(output, json.dumps(data, indent=2) + "\n")
        finish_json("diagnose", data)
        return
    recorder = Console(record=True, highlight=False, width=120, file=io.StringIO()) if output else None

    def emit(renderable) -> None:  # noqa: ANN001
        console.print(renderable)
        if recorder:
            recorder.print(renderable)

    table = Table(title="System", title_justify="left", show_header=False)
    table.add_column(style="bold")
    table.add_column(overflow="fold")
    for key, value in system.diagnostics(env.settings).items():
        table.add_row(key, value)
    emit(table)
    busy.start("Looking for flight controllers…")
    views = ops.list_devices(env)
    busy.stop()
    candidates = [view.candidate for view in views]
    if candidates:
        emit(_device_table(candidates))
        for view in views:
            cand = view.candidate
            if cand.problem:
                emit(escape(f"{cand.port_path}: {cand.problem.rendered.plain()}"))
            if view.dfu_access is not None:
                emit(f"{cand.port_path}: DFU device access for this user: {'yes' if view.dfu_access else 'NO'}")
    else:
        emit("No flight controller connected.")
    normal = [c for c in candidates if c.mode == NORMAL and c.identity]
    emit(f"Flight controllers found: {len(normal)} in normal mode, {len([c for c in candidates if c.mode == DFU])} in DFU mode")
    if output and recorder:
        _save_report(output, recorder.export_text())
        console.print(f"Report saved to {output}", markup=False)


def _save_report(output: Path, text: str) -> None:
    try:
        output.write_text(text)
    except OSError as exc:
        raise UserError("E_DISK", path=output, detail=f"The report cannot be written: {exc.strerror or exc}.") from None


def _port_line(port: ops.PortView) -> str:
    access = "" if port.accessible else " (no access for this user)"
    where = f" {port.device}" if port.device else ""
    return f"{port.mode:<6} USB port {port.port_path} [{port.usb_id}] {port.label}{where}{access}"


@app.command()
@guarded
def watch(
    interval: Annotated[float, typer.Option(help="Seconds between looks at the device list.")] = 1.0,
) -> None:
    """Show devices as they are plugged in, unplugged, or change mode. Opens nothing. Ctrl-C ends it."""
    env = make_env()
    ui = JsonUi() if state["json"] else None
    try:
        for change in ops.watch_ports(env, lambda: False, max(0.1, interval)):
            if ui:
                ui.emit("ports", serialize.port_change(change))
                continue
            for port in change.removed:
                console.print(f"- {_port_line(port)}", style="dim", markup=False)
            for port in change.added:
                console.print(f"+ {_port_line(port)}", markup=False)
            if not change.ports:
                console.print("Nothing connected.", style="dim")
    except KeyboardInterrupt:
        pass  # the normal way to end it


@app.command()
@guarded
def rescue(
    file: Annotated[Optional[Path], typer.Option("--file", "-f", help="The firmware file to flash, instead of "
                    "the last one this computer verified on this flight controller.")] = None,
) -> None:
    """For a flight controller that does not respond: enter DFU mode by hand, then flash firmware that worked."""
    if state["json"]:
        raise UserError("E_NEEDS_TERMINAL")
    env, ui = make_env(), make_ui()
    busy.start("Looking for the flight controller…")
    in_dfu, answering = ops.rescue_scan(env)
    busy.stop()
    if not in_dfu and answering:
        console.print(f"The flight controller answers normally ({answering[0].describe()}), so nothing needs "
                      "rescuing. Flash it step by step instead.", markup=False)
        return
    if not in_dfu:
        console.print("Put the flight controller in DFU mode by hand:", style="bold")
        console.print(GENERIC_DFU_INSTRUCTIONS, markup=False)
        busy.start("Waiting for a flight controller in DFU mode… (Ctrl-C gives up)")
        while not in_dfu:
            env.sleep(0.5)
            in_dfu = ops.rescue_scan(env)[0]
        busy.stop()
    chosen = in_dfu[0] if len(in_dfu) == 1 else ui.choose_device(in_dfu)
    if chosen is None:
        raise UserError("E_MULTIPLE", count=len(in_dfu))
    console.print(f"Found: {chosen.describe()}", markup=False)
    offer = ops.rescue_offer(env, chosen.usb.serial if chosen.usb else "")
    path = file
    if path is None and offer.file is not None:
        console.print(f"The last firmware this computer verified on this flight controller: version {offer.version} "
                      f"for {offer.board}, flashed {offer.flashed}.\n  {offer.file}", markup=False)
        if _ask("Flash this firmware?"):
            path = offer.file
    if path is None:
        if offer.board:
            console.print(f"When it was last flashed from this computer, this flight controller was a {offer.board}.",
                          markup=False)
        else:
            console.print("This computer has no record of this flight controller, and in DFU mode it cannot say "
                          "which board it is.")
        console.print("You need the firmware file for exactly its board: firmware for another board can leave it "
                      "without a gyro. `fpv-flasher firmware download --board NAME` gets the newest one for a board.")
        path = _ask_file()
        if path is None:
            console.print("Nothing was changed on the flight controller.", style="yellow")
            raise typer.Exit(1)
    wizard(file=path, port_path=chosen.port_path)


def _interactive() -> bool:
    """Someone is at a terminal to answer: the start menu is only shown then."""
    return console.is_terminal and sys.stdin.isatty()


def _show_help(ctx: typer.Context) -> None:
    console.print(ctx.get_help(), markup=False)
    show_briefing(briefing())


def _ask_file() -> Optional[Path]:
    """A firmware file that exists, or None when the user gives up."""
    while True:
        try:
            answer = Prompt.ask("Firmware file (empty to go back)", console=console, default="").strip()
        except EOFError:
            return None
        if not answer:
            return None
        path = Path(answer.strip("'\"")).expanduser()
        if path.is_file():
            return path
        console.print(f"There is no file at {escape(str(path))}.", style="yellow")


# What plain `fpv-flasher` offers. The first group flashes and ends the program; the second
# looks at something and comes back to the menu.
_MENU = (
    ("wizard", "Flash, step by step", "asks y/n before each step"),
    ("manual", "Flash, picking the steps yourself", "you choose which step to do"),
    ("file", "Flash a firmware file I already have", "instead of a download"),
    ("rescue", "My drone does not respond", "flash it from DFU mode"),
    ("restore", "Put my settings back from a backup", "shows the changes and asks first"),
    ("setup", "Set this computer up", "tools and access to the drone"),
    ("detect", "Show what is connected", "reads only"),
    ("help", "Show all commands", "for starting things directly"),
)


def _start_menu(ctx: typer.Context) -> None:
    """Plain `fpv-flasher`: choose what to do instead of remembering a command."""
    count = len(_MENU)
    while True:
        console.print()
        console.print(f"fpv-flasher {__version__}", style="bold")
        table = Table(show_header=False, box=None, padding=(0, 1))
        table.add_column(style="bold", justify="right")
        table.add_column(no_wrap=True)
        table.add_column(style="dim", overflow="fold")
        for number, (_, title, note) in enumerate(_MENU, 1):
            table.add_row(str(number), escape(title), escape(note))
        console.print(table)
        try:
            answer = Prompt.ask(f"What would you like to do? (1-{count}, q to quit)", console=console,
                                default="q").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return
        if answer in ("q", "quit", "exit", ""):
            return
        if not answer.isdigit() or not 1 <= int(answer) <= count:
            console.print(f"Type a number from 1 to {count}, or q.", style="yellow")
            continue
        key = _MENU[int(answer) - 1][0]
        if key == "wizard":
            return wizard()
        if key == "manual":
            return manual()
        if key == "file":
            path = _ask_file()
            if path is not None:
                return wizard(file=path)
            continue
        if key == "rescue":
            return rescue()
        try:
            if key == "restore":
                restore()
            elif key == "setup":
                setup()
            elif key == "detect":
                detect()
            else:
                _show_help(ctx)
        except typer.Exit:
            pass  # that command is over; the menu goes on


def main() -> None:
    app()


if __name__ == "__main__":
    main()
