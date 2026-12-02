"""Stop requests without a keyboard, the operations layer, and the commands end to end."""

from __future__ import annotations

import json
import shutil
import threading

import pytest
from typer.testing import CliRunner

from fpv_flasher import cli, ops, records, system
from fpv_flasher.classify import Outcome, Transfer, classify_transfer
from fpv_flasher.control import Control
from fpv_flasher.dfu import RunResult
from fpv_flasher.flash import run_flash
from fpv_flasher.gate import Status
from fpv_flasher.messages import UserError
from fpv_flasher.model import FlashOptions
from fpv_flasher.ui import OutputSafe, Phase, Question

from conftest import BOARD, FakeFc, FakeUi


def codes(result):
    return [m.code for m in result.messages]


# --- verdicts -----------------------------------------------------------------------
def test_a_run_that_could_not_be_stopped_is_never_called_untouched():
    run = RunResult(["dfu-util"], None, "Opening DFU capable USB device...\n", cancelled=True, still_running=True)
    assert classify_transfer([run], False) is Transfer.CANCELLED
    stopped = RunResult(["dfu-util"], None, "Opening DFU capable USB device...\n", cancelled=True)
    assert classify_transfer([stopped], False) is Transfer.CANCELLED_UNTOUCHED


def test_the_dfu_suffix_notice_is_not_the_error():
    run = RunResult(["dfu-util"], 74, "dfu-util: A valid DFU suffix will be required in a future dfu-util release\n"
                                      "Error: Page at 0x08004000 can not be erased\n")
    assert run.last_error() == "Error: Page at 0x08004000 can not be erased"


def test_outcomes_carry_their_own_exit_code_and_checklist_rule():
    assert Outcome.FLASH_SUCCESS.exit_code == 0 and Outcome.DRY_RUN_PASSED.exit_code == 0
    assert Outcome.WRITTEN_IDENTITY_UNVERIFIED.exit_code == 3
    assert Outcome.TRANSFER_COMPLETE_RESET_UNCONFIRMED.exit_code == 3
    assert {o.exit_code for o in (Outcome.FLASH_FAILED, Outcome.RESULT_UNCERTAIN, Outcome.CANCELLED)} == {1}
    assert not Outcome.CANCELLED.needs_checklist and not Outcome.DRY_RUN_PASSED.needs_checklist
    assert Outcome.RESULT_UNCERTAIN.needs_checklist
    assert all(o.summary for o in Outcome)


def test_unconfirmed_transfer_that_restarts_is_explained(env, world, hex_file):
    world.set("scenario", "exit0_silent")
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.RESULT_UNCERTAIN and codes(result) == ["W_TRANSFER_UNCONFIRMED"]


# --- stopping without a keyboard ----------------------------------------------------
def test_a_stop_request_before_the_write_cancels_cleanly(env, world, hex_file):
    control = Control()
    control.press()
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi(), control)
    assert result.outcome is Outcome.CANCELLED and codes(result) == ["I_STOPPED_EARLY"]
    assert result.backup_dir is not None and result.identity_before.board == BOARD
    assert world.write_calls() == []


def test_a_stop_request_while_waiting_for_manual_dfu_does_not_claim_dfu_mode(env, world, hex_file):
    world.variant = b"INAV"  # no restart command: the user is asked to enter DFU by hand
    control = Control()
    env.sleep = lambda seconds: control.press()
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi(), control)
    assert result.outcome is Outcome.CANCELLED and codes(result) == ["I_STOPPED_EARLY"]
    assert world.mode == "normal" and world.write_calls() == []


def test_ctrl_c_while_waiting_for_manual_dfu_does_not_claim_dfu_mode(env, world, hex_file):
    world.variant = b"INAV"

    def interrupted(seconds):
        raise KeyboardInterrupt

    env.sleep = interrupted
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert codes(result) == ["I_STOPPED_EARLY"]


def test_a_stop_request_once_in_dfu_says_so(env, world, hex_file):
    control = Control()

    class StopAtPrompt(FakeUi):
        def ask_text(self, prompt):
            control.press()
            return super().ask_text(prompt)

    result = run_flash(env, FlashOptions(file=hex_file), StopAtPrompt(), control)
    assert result.outcome is Outcome.CANCELLED and codes(result) == ["I_STOPPED_IN_DFU"]
    assert world.write_calls() == []


def test_a_flash_runs_off_the_main_thread_and_can_be_aborted_there(env, world, hex_file):
    control = Control()

    class Abort(FakeUi):
        def progress(self, event):
            if event.stage == "Erase" and event.percent == 100 and len(control.presses) < 2:
                control.press()
                control.press()

    box = {}
    worker = threading.Thread(target=lambda: box.update(result=run_flash(env, FlashOptions(file=hex_file), Abort(), control)))
    worker.start()
    worker.join(60)
    assert box["result"].outcome is Outcome.FLASH_FAILED and "E_CANCELLED_DURING" in codes(box["result"])


def test_a_whole_flash_succeeds_off_the_main_thread(env, world, hex_file):
    box = {}
    worker = threading.Thread(target=lambda: box.update(result=run_flash(env, FlashOptions(file=hex_file), FakeUi())))
    worker.start()
    worker.join(60)
    assert box["result"].outcome is Outcome.FLASH_SUCCESS


# --- a failing display never changes the verdict -------------------------------------
def test_a_display_that_fails_after_the_write_does_not_change_the_result(env, world, hex_file):
    class Broken(FakeUi):
        def progress_done(self):
            raise RuntimeError("window closed")

        def phase(self, phase):
            if phase in (Phase.WRITING, Phase.WAITING_FOR_RESTART):
                raise RuntimeError("window closed")

    result = run_flash(env, FlashOptions(file=hex_file), Broken())
    assert result.outcome is Outcome.FLASH_SUCCESS


def test_output_safe_passes_questions_through_untouched():
    class Ui(FakeUi):
        def phase(self, phase):
            raise RuntimeError

        def confirm(self, question):
            raise RuntimeError("questions are not swallowed")

    safe = OutputSafe(Ui())
    safe.phase(Phase.WRITING)
    with pytest.raises(RuntimeError):
        safe.confirm("?")


# --- the settings command line is always left and the port released --------------------
class TrackedFc(FakeFc):
    opened: list["TrackedFc"] = []

    def __init__(self, world, fail_on=b""):
        super().__init__(world)
        self.closed, self.fail_on, self.written = False, fail_on, bytearray()
        TrackedFc.opened.append(self)

    def write(self, data):
        self.written += data
        if self.fail_on and data == self.fail_on:
            raise UserError("E_SERIAL_LOST", port="fake")
        super().write(data)

    def close(self):
        self.closed = True


@pytest.fixture
def tracked(env, world):
    TrackedFc.opened = []
    env.open_transport = lambda device: TrackedFc(world)
    return TrackedFc.opened


def test_port_is_released_when_entering_the_command_line_fails(env, world, hex_file, tracked):
    def flaky(device):
        # Identity requests work; the command line (entered with "#") loses the connection.
        return TrackedFc(world, fail_on=b"#")

    env.open_transport = flaky
    with pytest.raises(UserError) as err:
        run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert err.value.code == "E_PREFLIGHT"
    assert tracked and all(fc.closed for fc in tracked)
    assert bytes(tracked[-1].written).endswith(b"exit\n")  # it may be in the command line: leave it


def test_port_is_released_after_every_flash(env, world, hex_file, tracked):
    assert run_flash(env, FlashOptions(file=hex_file), FakeUi()).outcome is Outcome.FLASH_SUCCESS
    assert all(fc.closed for fc in tracked)


def test_backup_operation_saves_and_releases(env, world, tracked):
    saved = ops.take_backup(env, None, True, lambda candidates: candidates[0])
    assert sorted(saved.files) == ["diff_all.txt", "dump.txt", "version.txt"]
    assert all(fc.closed for fc in tracked) and bytes(tracked[-1].written).endswith(b"exit\n")
    system.FlashLock(env.settings).acquire()  # the lock was given back


def test_backup_operation_refuses_dfu_mode(env, world):
    world.set("mode", "dfu")
    with pytest.raises(UserError) as err:
        ops.take_backup(env, None, False, lambda candidates: candidates[0])
    assert err.value.code == "E_BACKUP_IN_DFU"


# --- records ---------------------------------------------------------------------------
def test_verify_ignores_a_flash_of_another_flight_controller(env, world, hex_file):
    run_flash(env, FlashOptions(file=hex_file), FakeUi())
    first = lambda candidates: candidates[0]  # noqa: E731
    same = ops.verify(env, None, first)
    assert same.ok and same.version_ok is True and same.messages == []

    other = world.list_usb()[0]
    other.serial = "ANOTHER_DRONE"
    port = world.list_serial()[0]
    port.serial = "ANOTHER_DRONE"
    port.port_path = other.port_path = "9-4"
    env.list_usb, env.list_serial = (lambda: [other]), (lambda: [port])
    world.set("version", "4.5.1")
    report = ops.verify(env, None, first)
    assert report.record is None and [m.code for m in report.messages] == ["I_NO_RECORD_FOR_DEVICE"]
    assert report.ok  # nothing to compare is not a mismatch


def test_verify_reports_a_wrong_version_for_the_same_flight_controller(env, world, hex_file):
    run_flash(env, FlashOptions(file=hex_file), FakeUi())
    world.set("version", "4.5.1")
    report = ops.verify(env, None, lambda candidates: candidates[0])
    assert not report.ok and [m.code for m in report.messages] == ["W_VERSION_MISMATCH"]


def test_verify_with_no_records_at_all(env, world):
    report = ops.verify(env, None, lambda candidates: candidates[0])
    assert report.ok and [m.code for m in report.messages] == ["I_NO_LAST_FLASH"]


def test_a_record_that_is_not_a_record_is_ignored(env):
    env.settings.state_dir.mkdir(parents=True)
    (env.settings.state_dir / "last_flash.json").write_text("[1, 2]")
    assert records.load_record(env.settings) is None
    (env.settings.state_dir / "last_flash.json").write_text('{"status": "sta')  # cut short
    assert records.load_record(env.settings) is None


def test_an_unfinished_flash_is_kept_in_the_history(env):
    records.save_record(env.settings, {"status": "started", "file": "a.hex"})
    records.save_record(env.settings, {"status": "started", "file": "b.hex"})
    assert [(e["file"], e["status"]) for e in records.load_history(env.settings)] == [("a.hex", "UNFINISHED")]
    assert json.loads((env.settings.state_dir / "last_flash.json").read_text())["file"] == "b.hex"
    assert not list(env.settings.state_dir.glob("*.tmp"))


def test_known_device_passes_quietly_and_is_only_remembered_after_success(env, world, hex_file):
    world.set("scenario", "vanish")
    run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert records.remembered_dfu_serial(env.settings, "FAKESERIAL01") is None  # a failed flash proves nothing
    world.set("scenario", "ok")
    world.set("mode", "normal")
    run_flash(env, FlashOptions(file=hex_file), FakeUi())
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    same = [c for c in result.checks if c.name.startswith("Same device")]
    assert [c.status for c in same] == [Status.PASS]


def test_a_damaged_known_devices_file_is_ignored(env, world, hex_file):
    env.settings.state_dir.mkdir(parents=True)
    (env.settings.state_dir / "known_devices.json").write_text("not json")
    assert run_flash(env, FlashOptions(file=hex_file), FakeUi()).outcome is Outcome.FLASH_SUCCESS
    assert records.remembered_dfu_serial(env.settings, "FAKESERIAL01") == "FAKESERIAL01"


# --- setup checks ----------------------------------------------------------------------
def test_an_untested_dfu_util_version_warns_but_does_not_block(env, world, hex_file, monkeypatch):
    assert system.dfu_util_tested("dfu-util 0.11") and not system.dfu_util_tested("dfu-util 0.9")
    assert not system.dfu_util_tested("something else")
    monkeypatch.setattr(system, "TESTED_DFU_UTIL", ("9.9",))
    ui = FakeUi()
    result = run_flash(env, FlashOptions(file=hex_file), ui)
    assert result.outcome is Outcome.FLASH_SUCCESS
    assert any(getattr(w, "code", "") == "W_DFU_UTIL_VERSION" for w in ui.plans[0][2])


def test_a_system_installed_tool_is_accepted_for_sudo():
    system.check_safe_for_sudo(shutil.which("sh"))


def test_sudo_goes_through_the_environment(env, world, hex_file, monkeypatch):
    asked = []
    env.authenticate = lambda: asked.append(1) or False
    monkeypatch.setattr(system, "check_safe_for_sudo", lambda binary: None)
    with pytest.raises(UserError) as err:
        run_flash(env, FlashOptions(file=hex_file, sudo=True), FakeUi())
    assert asked == [1] and err.value.code == "E_PREFLIGHT"
    assert world.cli_entered == 0  # refused before the flight controller was touched


def test_rule_install_goes_through_the_environment(env, tmp_path):
    ran = []
    env.run_privileged = lambda command, stdin: ran.append(command[0]) or True
    ops.install_rules(env, ["RULE"])
    assert ran == ["tee", "udevadm", "udevadm"]
    env.run_privileged = lambda command, stdin: False
    with pytest.raises(UserError) as err:
        ops.install_rules(env, ["RULE"])
    assert err.value.code == "E_SUDO"


def test_access_report_only_offers_rules_for_flight_controllers(env, world, monkeypatch):
    monkeypatch.setattr(system, "existing_rules", lambda *a: [])
    fc = world.list_serial()[0]
    modem = type(fc)("modem-0", "9-2", "aaaa", "bbbb", "M", "A modem", True)
    env.list_serial = lambda: [fc, modem]
    transport = env.open_transport

    def answer(device):
        if device == "modem-0":
            raise UserError("E_NO_MSP", port=device)
        return transport(device)

    env.open_transport = answer
    report = ops.access_report(env)
    assert [row.kind for row in report.rows] == ["flight controller", "other serial"]
    assert len(report.missing_rules) == 1 and "5678" in report.missing_rules[0] and "bbbb" not in report.missing_rules[0]


# --- commands, end to end ----------------------------------------------------------------
@pytest.fixture
def run(env, monkeypatch):
    """Run a command the way a user would; returns (exit code, everything shown)."""
    import io

    from rich.console import Console

    monkeypatch.setattr(cli, "make_env", lambda: env)

    def invoke(*args, typed=""):
        out = io.StringIO()
        monkeypatch.setattr(cli, "console", Console(file=out, width=200, highlight=False))
        result = CliRunner().invoke(cli.app, list(args), input=typed)
        return result.exit_code, out.getvalue()

    return invoke


def test_detect_command(run, world):
    code, shown = run("detect")
    assert code == 0 and BOARD in shown and "NORMAL" in shown
    world.set("mode", "gone")
    code, shown = run("detect")
    assert code == 1 and "E_NO_DEVICE" in shown


def test_backup_command(run, env):
    code, shown = run("backup")
    assert code == 0 and "Backup saved and verified" in shown and "diff_all.txt" in shown
    assert len(list(env.settings.backup_dir.iterdir())) == 1


def test_flash_command_dry_run_exits_zero(run, hex_file, world):
    code, shown = run("flash", "--file", str(hex_file), "--dry-run")
    assert code == 0 and "Dry run finished" in shown and world.write_calls() == []


def test_flash_command_blocked_exits_one(run, tmp_path, world):
    code, shown = run("flash", "--file", str(tmp_path / "missing.hex"))
    assert code == 1 and "E_PREFLIGHT" in shown and world.write_calls() == []


def test_flash_command_exit_codes_follow_the_outcome(run, hex_file, world, monkeypatch):
    ui = FakeUi()
    monkeypatch.setattr(cli, "RichUi", lambda: ui)
    code, shown = run("flash", "--file", str(hex_file))
    assert code == 0 and "FLASH_SUCCESS" in shown and "Before you fly" in shown

    code, shown = run("flash", "--file", str(hex_file))  # the same build again: written, not provable
    assert code == 3 and "WRITTEN_IDENTITY_UNVERIFIED" in shown and "Before you fly" in shown

    world.set("scenario", "vanish")
    code, shown = run("flash", "--file", str(hex_file))
    assert code == 1 and "FLASH_FAILED" in shown and "E_FLASH_INTERRUPTED" in shown


def test_flash_command_cancelled_shows_no_checklist(run, hex_file, monkeypatch):
    monkeypatch.setattr(cli, "RichUi", lambda: FakeUi(typed="no"))
    code, shown = run("flash", "--file", str(hex_file))
    assert code == 1 and "CANCELLED" in shown and "Before you fly" not in shown


def test_the_command_line_passes_on_exactly_what_was_typed(monkeypatch):
    from rich.prompt import PromptBase

    monkeypatch.setattr(PromptBase, "ask", classmethod(lambda cls, *a, **k: "flash"))
    assert cli.RichUi().ask_text(Question("confirm_flash", "Type FLASH to continue", "FLASH")) == "flash"


def test_verify_and_history_commands_with_nothing_recorded(run):
    code, shown = run("history")
    assert code == 0 and "No flashes have been recorded" in shown
    code, shown = run("verify")
    assert code == 0 and "I_NO_LAST_FLASH" in shown


def test_verify_command_after_a_flash(run, hex_file, world, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(cli, "RichUi", lambda: FakeUi())
        assert run("flash", "--file", str(hex_file))[0] == 0
    code, shown = run("verify")
    assert code == 0 and "Version matches the last flashed file" in shown
    code, shown = run("history")
    assert code == 0 and "FLASH_SUCCESS" in shown and "betaflight_2026" in shown
    world.set("version", "4.5.1")
    code, shown = run("verify")
    assert code == 1 and "W_VERSION_MISMATCH" in shown
    world.set("mode", "dfu")
    code, shown = run("verify")
    assert code == 1 and "W_STAYS_DFU" in shown


def test_permissions_command(run, env, monkeypatch):
    monkeypatch.setattr(system, "existing_rules", lambda *a: [])
    ran = []
    env.run_privileged = lambda command, stdin: ran.append(command) or True
    code, shown = run("permissions")
    assert code == 0 and "Flight controller" in shown and "permissions --install" in shown and ran == []
    code, shown = run("permissions", "--install", typed="n\n")
    assert code == 0 and "Nothing was changed" in shown and ran == []
    code, shown = run("permissions", "--install", typed="y\n")
    assert code == 0 and "Rules installed" in shown and [c[0] for c in ran] == ["tee", "udevadm", "udevadm"]
