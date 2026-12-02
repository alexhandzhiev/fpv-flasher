"""End-to-end workflow against a simulated flight controller and a fake dfu-util.

These tests never touch real hardware.
"""


import pytest

from fpv_flasher import system
from fpv_flasher.classify import Outcome
from fpv_flasher.flash import run_flash
from fpv_flasher.gate import Gate, PreflightError, Status
from fpv_flasher.model import CONFIRM_WORD, CONFIRM_WORD_BLIND, FlashOptions
from fpv_flasher.plan import build_plan
from fpv_flasher.records import load_record
from fpv_flasher.ui import Phase

from conftest import BOARD, FLASH_BASE, FakeUi, firmware_bytes, make_hex


def status_of(checks, name_part):
    return next(c.status for c in checks if name_part in c.name)


def messages_of(result):
    return [m.code for m in result.messages]


def assert_nothing_written(world):
    assert world.write_calls() == [], "dfu-util was asked to write"
    assert world.flashed() == {}


# --- the good path ---------------------------------------------------------
def test_full_flash_from_normal_mode(env, world, hex_file):
    ui = FakeUi()
    result = run_flash(env, FlashOptions(file=hex_file), ui)
    assert result.outcome is Outcome.FLASH_SUCCESS
    # The simulated flight controller runs old firmware: it reports no sensors, and the file is a newer series.
    advisory = {"Sensors detected by the firmware running now": Status.NOT_POSSIBLE, "Version change": Status.WARN}
    assert all(c.status is advisory.get(c.name, Status.PASS) for c in result.checks)
    # the binary image was written, not the HEX text
    assert world.flashed() == {FLASH_BASE: firmware_bytes()}
    write = world.write_calls()
    assert len(write) == 1
    args = write[0].split()
    assert args[args.index("-p") + 1] == "9-1"
    assert args[args.index("-S") + 1] == "FAKESERIAL01"
    assert args[args.index("-a") + 1] == "0"
    assert args[args.index("-s") + 1] == f"{FLASH_BASE:#010x}:leave"
    assert args[args.index("-D") + 1].endswith(".bin")
    # backup exists and was taken before the write
    assert result.backup_dir and (result.backup_dir / "diff_all.txt").is_file()
    assert result.identity_before.version == "2025.12.2"
    assert result.identity_after.version == "2026.6.2"
    assert ("Erase", 100) in ui.progress_events and ("Download", 100) in ui.progress_events
    lines = dict(result.lines)
    assert set(lines) == {"Transfer", "Read-back", "Restart", "Firmware identity", "Sensors", "Configuration"}
    assert "unchanged" in lines["Configuration"]
    assert load_record(env.settings)["status"] == "FLASH_SUCCESS"
    assert ui.asked_typed == 1


def test_plan_shows_command_and_sources(env, world, hex_file):
    ui = FakeUi()
    run_flash(env, FlashOptions(file=hex_file), ui)
    rows, command, warnings = ui.plans[0]
    plan = dict(rows)
    assert BOARD in plan["Flight controller"]
    assert "from the HEX file" in plan["Write"]
    assert "detected" in plan["Device"]
    assert "-D" in command and command.startswith(env.settings.dfu_util)
    assert any("erased" in str(w) for w in warnings)


def test_leave_status_error_is_not_a_failure(env, world, hex_file):
    world.set("scenario", "leave_error")
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.FLASH_SUCCESS


def test_no_restart_is_reported_as_unconfirmed(env, world, hex_file):
    world.set("scenario", "noreset")
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.TRANSFER_COMPLETE_RESET_UNCONFIRMED
    assert messages_of(result) == ["W_STAYS_DFU"]
    assert dict(result.lines)["Restart"] == "NOT confirmed"


def test_wrong_version_after_flash_is_uncertain(env, world, hex_file):
    world.set("next_version", "25.12.2")
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.RESULT_UNCERTAIN
    assert "W_VERSION_MISMATCH" in messages_of(result)


def test_exit_code_alone_is_not_trusted(env, world, hex_file):
    # dfu-util exits 0 but never says the write completed; the FC even comes back with the
    # expected version. Still not a success.
    world.set("scenario", "exit0_silent")
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.RESULT_UNCERTAIN
    assert "UNCERTAIN" in dict(result.lines)["Transfer"]


def test_unexpected_exit_after_success_text_is_not_trusted(env, world, hex_file):
    # The counterpart of the known leave error: the right text, but an exit that is neither 0
    # nor the documented status error after a restart request.
    world.set("scenario", "odd_exit")
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is not Outcome.FLASH_SUCCESS


def test_connection_lost_mid_write(env, world, hex_file):
    world.set("scenario", "vanish")
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.FLASH_FAILED
    assert messages_of(result) == ["E_FLASH_INTERRUPTED"]
    assert "not damaged" in result.messages[0].fix


def test_write_that_never_starts(env, world, hex_file):
    world.set("scenario", "nostart")
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.FLASH_FAILED
    assert messages_of(result) == ["E_FLASH_NOT_STARTED"]
    assert "Nothing was changed" in result.messages[0].fix


# --- read-back (experimental) ---------------------------------------------------
def test_readback_match(env, world, hex_file):
    result = run_flash(env, FlashOptions(file=hex_file, readback=True), FakeUi())
    assert result.outcome is Outcome.FLASH_SUCCESS
    assert dict(result.lines)["Read-back"] == "matches the firmware file"
    write = world.write_calls()[0].split()
    assert ":leave" not in write[write.index("-s") + 1]  # stays in DFU until compared
    assert not list(env.settings.image_dir.glob("readback-*"))


def test_readback_mismatch_fails_and_stays_in_dfu(env, world, hex_file):
    world.set("scenario", "badread")
    result = run_flash(env, FlashOptions(file=hex_file, readback=True), FakeUi())
    assert result.outcome is Outcome.FLASH_FAILED
    assert messages_of(result) == ["E_READBACK_DIFF"]
    assert world.mode == "dfu"


# --- confirmation ------------------------------------------------------------
def test_not_typing_flash_cancels(env, world, hex_file):
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi(typed=False))
    assert result.outcome is Outcome.CANCELLED
    assert_nothing_written(world)


def test_declining_the_dfu_restart_cancels(env, world, hex_file):
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi(confirm=False))
    assert result.outcome is Outcome.CANCELLED
    assert world.mode == "normal"
    assert_nothing_written(world)


# --- dry run ---------------------------------------------------------------
def test_dry_run_touches_nothing(env, world, hex_file):
    ui = FakeUi()
    result = run_flash(env, FlashOptions(file=hex_file, dry_run=True), ui)
    assert result.outcome is Outcome.DRY_RUN_PASSED
    assert world.mode == "normal"
    assert world.cli_entered == 0  # no backup: that would restart the flight controller
    assert world.calls() == []
    assert status_of(result.checks, "backup") is Status.NOT_RUN
    assert ui.asked_typed == 0


def test_dry_run_in_dfu_runs_stage_b(env, world, hex_file):
    world.set("mode", "dfu")
    result = run_flash(env, FlashOptions(file=hex_file, dry_run=True), FakeUi())
    assert result.outcome is Outcome.DRY_RUN_PASSED
    assert status_of(result.checks, "fits") is Status.PASS
    assert_nothing_written(world)


# --- starting in DFU mode -----------------------------------------------------
def test_start_in_dfu_marks_checks_not_possible(env, world, hex_file):
    world.set("mode", "dfu")
    ui = FakeUi()
    result = run_flash(env, FlashOptions(file=hex_file), ui)
    assert result.outcome is Outcome.FLASH_SUCCESS
    for name in ("identity", "backup", "matches the board"):
        assert status_of(result.checks, name) is Status.NOT_POSSIBLE
    _, _, warnings = ui.plans[0]
    assert any(getattr(w, "code", "") == "W_DFU_NO_BACKUP" for w in warnings)
    assert dict(ui.plans[0][0])["Backup"] == "NONE"


# --- every preflight failure blocks the write ---------------------------------
def expect_blocked(env, world, opts, check_part, code=None):
    ui = FakeUi()
    with pytest.raises(PreflightError) as err:
        run_flash(env, opts, ui)
    assert_nothing_written(world)
    assert ui.asked_typed == 0
    assert ui.reports, "the report must be shown"
    failed = [c for c in ui.reports[-1] if c.status is Status.FAIL]
    assert any(check_part in c.name for c in failed), [c.name for c in failed]
    if code:
        assert code in [c.message.code for c in failed]
    assert "Nothing was changed" in err.value.rendered.fix
    return err.value


def test_blocked_dfu_util_missing(env, world, hex_file):
    env.settings.dfu_util = "no-such-dfu-util-anywhere"
    expect_blocked(env, world, FlashOptions(file=hex_file), "dfu-util", "E_DFU_UTIL_MISSING")
    assert world.mode == "normal" and world.cli_entered == 0


def test_blocked_no_disk_space(env, world, hex_file):
    env.settings.min_free_bytes = 1 << 60
    expect_blocked(env, world, FlashOptions(file=hex_file), "Work folders", "E_DISK")
    assert world.cli_entered == 0


def test_blocked_other_flash_running(env, world, hex_file):
    other = system.FlashLock(env.settings)
    other.acquire()
    try:
        expect_blocked(env, world, FlashOptions(file=hex_file), "No other flash", "E_LOCKED")
    finally:
        other.release()


def test_blocked_corrupt_firmware(env, world, tmp_path):
    bad = tmp_path / "bad.hex"
    bad.write_text(":10000000FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF99\n:00000001FF\n")
    expect_blocked(env, world, FlashOptions(file=bad), "Firmware file", "E_HEX_CORRUPT")
    assert world.mode == "normal"


def test_blocked_address_given_with_hex(env, world, hex_file):
    expect_blocked(env, world, FlashOptions(file=hex_file, address=0x1000), "Firmware file", "E_ADDRESS_WITH_HEX")


def test_blocked_nothing_connected(env, world, hex_file):
    world.set("mode", "gone")
    expect_blocked(env, world, FlashOptions(file=hex_file), "device selected", "E_NO_DEVICE")


def test_blocked_serial_permission(env, world, hex_file):
    world.serial_accessible = False
    expect_blocked(env, world, FlashOptions(file=hex_file), "device selected", "E_NO_ACCESS_SERIAL")


def test_blocked_several_devices_and_no_choice(env, world, hex_file):
    one = world.list_serial
    env.list_serial = lambda: one() + [type(one()[0])("fake-serial-1", "9-2", "1234", "5678", "X", "Other", True)]
    with pytest.raises(PreflightError):
        run_flash(env, FlashOptions(file=hex_file), FakeUi(choice=None))
    assert_nothing_written(world)


def test_blocked_backup_cannot_be_saved(env, world, hex_file):
    env.settings.data_dir.mkdir(parents=True)
    env.settings.backup_dir.mkdir()
    real = system.check_workdirs
    try:
        system.check_workdirs = lambda settings: None
        env.settings.backup_dir.chmod(0o500)
        expect_blocked(env, world, FlashOptions(file=hex_file), "backup", "E_BACKUP_FAILED")
    finally:
        system.check_workdirs = real
        env.settings.backup_dir.chmod(0o700)
    assert world.mode == "normal"  # never rebooted into DFU


def test_blocked_dfu_permission(env, world, hex_file):
    world.usb_accessible = False
    err = expect_blocked(env, world, FlashOptions(file=hex_file), "can be opened", "E_NO_ACCESS_DFU")
    assert err.code == "E_PREFLIGHT_DFU" and "reconnect" in err.rendered.fix


def test_blocked_dfu_util_cannot_open_device(env, world, hex_file):
    world.set("scenario", "perm")
    expect_blocked(env, world, FlashOptions(file=hex_file), "can be opened", "E_NO_ACCESS_DFU")


def test_blocked_no_memory_layout(env, world, hex_file):
    world.set("layout", "UNKNOWN")
    expect_blocked(env, world, FlashOptions(file=hex_file), "Memory", None)


def test_blocked_firmware_for_another_address(env, world, tmp_path):
    other = tmp_path / "other.hex"
    other.write_text(make_hex(0x20000000, firmware_bytes()))
    expect_blocked(env, world, FlashOptions(file=other), "Memory area", "E_NO_ALT")


def test_blocked_firmware_too_big(env, world, tmp_path):
    world.set("layout", "@Internal Flash  /0x00400000/01*01Kg")
    big = tmp_path / "big.hex"
    big.write_text(make_hex(FLASH_BASE, firmware_bytes(size=4096)))
    expect_blocked(env, world, FlashOptions(file=big), "fits", "E_NO_FIT")


def test_blocked_firmware_file_changed_after_check(env, world, hex_file):
    class Tamper(FakeUi):
        def confirm(self, question):
            hex_file.write_text(make_hex(FLASH_BASE, firmware_bytes(size=4096)))
            return True

    ui = Tamper()
    with pytest.raises(PreflightError):
        run_flash(env, FlashOptions(file=hex_file), ui)
    assert_nothing_written(world)
    assert any(c.status is Status.FAIL and "unchanged" in c.name for c in ui.reports[-1])


def test_prepared_image_tampered_after_confirmation(env, world, hex_file):
    from fpv_flasher.messages import UserError

    class Tamper(FakeUi):
        def ask_text(self, prompt):
            for path in env.settings.image_dir.glob("*.bin"):
                path.write_bytes(b"tampered")
            return super().ask_text(prompt)

    with pytest.raises(UserError) as err:
        run_flash(env, FlashOptions(file=hex_file), Tamper())
    assert err.value.code == "E_IMAGE_CHANGED"
    assert_nothing_written(world)


def test_auto_dfu_failure_says_not_in_dfu(env, world, hex_file):
    from fpv_flasher.messages import UserError

    world.variant = b"BTFL"
    original = world.set

    def stuck(key, value):
        if (key, value) != ("mode", "dfu"):
            original(key, value)

    world.set = stuck
    with pytest.raises(UserError) as err:
        run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert err.value.code == "E_NOT_IN_DFU"
    assert err.value.rendered.what == "You're not in DFU mode."
    assert_nothing_written(world)


def _for_board(tmp_path, board):
    path = tmp_path / f"betaflight_2026.6.2_STM32G474_{board}_06f80064.hex"
    path.write_text(make_hex(FLASH_BASE, firmware_bytes(board)))
    return path


@pytest.mark.parametrize("board", ["OTHERBOARD", "TESTBOARD", "TESTBOARD_V3"])
def test_firmware_for_another_board_or_version_of_it_is_blocked(env, world, tmp_path, board):
    expect_blocked(env, world, FlashOptions(file=_for_board(tmp_path, board)), "matches the board",
                   "E_TARGET_MISMATCH")
    expect_blocked(env, world, FlashOptions(file=_for_board(tmp_path, board), dry_run=True), "matches the board")


# --- warnings need the typed word but do not block ------------------------------
def test_target_mismatch_warns_when_allowed(env, world, tmp_path):
    path = _for_board(tmp_path, "OTHERBOARD")
    ui = FakeUi(typed=False)
    result = run_flash(env, FlashOptions(file=path, other_board=True), ui)
    assert status_of(result.checks, "matches the board") is Status.WARN
    assert any(getattr(w, "code", "") == "W_TARGET_MISMATCH" for w in ui.plans[0][2])
    assert result.outcome is Outcome.CANCELLED
    assert_nothing_written(world)


# --- .bin files ------------------------------------------------------------
def test_bin_address_comes_from_the_device(env, world, tmp_path):
    path = tmp_path / "custom.bin"
    path.write_bytes(firmware_bytes())
    ui = FakeUi()
    result = run_flash(env, FlashOptions(file=path), ui)
    assert result.outcome is Outcome.FLASH_SUCCESS
    args = world.write_calls()[0].split()
    assert args[args.index("-s") + 1].startswith(f"{FLASH_BASE:#010x}")
    assert "start of the device flash" in dict(ui.plans[0][0])["Write"]


def test_full_erase_is_explicit(env, world, hex_file):
    ui = FakeUi()
    run_flash(env, FlashOptions(file=hex_file, full_erase=True), ui)
    args = world.write_calls()[0].split()
    assert "mass-erase" in args[args.index("-s") + 1]
    assert "WHOLE CHIP" in dict(ui.plans[0][0])["Erase"]


def test_non_betaflight_asks_for_manual_dfu(env, world, hex_file):
    world.variant = b"INAV"
    ui = FakeUi()
    from fpv_flasher.messages import UserError

    with pytest.raises(UserError) as err:
        run_flash(env, FlashOptions(file=hex_file), ui)
    assert err.value.code == "E_NOT_IN_DFU"
    assert "I_MANUAL_DFU" in [m.code for m in ui.messages]
    assert_nothing_written(world)


# --- HEX files with separate blocks ----------------------------------------------
def test_separate_blocks_are_written_separately_and_the_gap_is_untouched(env, world, tmp_path):
    head, body = bytes(range(200)), firmware_bytes()
    path = tmp_path / f"betaflight_2026.6.2_STM32G474_{BOARD}_06f80064.hex"
    path.write_text(make_hex(FLASH_BASE, head, (FLASH_BASE + 0x6000, body)))
    ui = FakeUi()
    result = run_flash(env, FlashOptions(file=path), ui)
    assert result.outcome is Outcome.FLASH_SUCCESS
    assert world.flashed() == {FLASH_BASE: head, FLASH_BASE + 0x6000: body}
    specs = [c.split()[c.split().index("-s") + 1] for c in world.write_calls()]
    # The first block goes last and carries the restart request: the bootloader starts the
    # firmware at that run's address. (The stand-in device does not come back otherwise.)
    assert specs == [f"{FLASH_BASE + 0x6000:#010x}", f"{FLASH_BASE:#010x}:leave"]
    assert result.identity_after.version == "2026.6.2"
    assert "written last" in dict(ui.plans[0][0])["Start from"]
    assert "2 blocks" in dict(result.lines)["Transfer"]
    assert "Left untouched" in dict(ui.plans[0][0])
    assert ("Download 2/2", 100) in ui.progress_events


def test_blocks_sharing_an_erase_page_are_written_together(env, world, tmp_path):
    # the fake device has 4 KiB pages; both blocks are inside the first page
    first, second = b"\x11" * 64, b"\x22" * 64
    path = tmp_path / "two.hex"
    path.write_text(make_hex(FLASH_BASE, first, (FLASH_BASE + 0x100, second)))
    run_flash(env, FlashOptions(file=path), FakeUi())
    written = world.flashed()
    assert list(written) == [FLASH_BASE]
    assert written[FLASH_BASE] == first + b"\xff" * (0x100 - 64) + second


def test_readback_checks_every_block(env, world, tmp_path):
    path = tmp_path / "two.hex"
    path.write_text(make_hex(FLASH_BASE, bytes(range(200)), (FLASH_BASE + 0x6000, firmware_bytes())))
    result = run_flash(env, FlashOptions(file=path, readback=True), FakeUi())
    assert result.outcome is Outcome.FLASH_SUCCESS
    uploads = [c for c in world.calls() if "-U" in c.split()]
    assert len(uploads) == 3  # two comparisons, then the restart request


def test_failure_in_second_block_is_a_failed_flash(env, world, tmp_path):
    path = tmp_path / "two.hex"
    path.write_text(make_hex(FLASH_BASE, bytes(range(200)), (FLASH_BASE + 0x6000, firmware_bytes())))

    class FailSecond(FakeUi):
        def progress(self, event):
            if event.label == "Download 1/2" and event.percent == 100:
                world.set("scenario", "vanish")

    result = run_flash(env, FlashOptions(file=path), FailSecond())
    assert result.outcome is Outcome.FLASH_FAILED
    assert messages_of(result) == ["E_FLASH_INTERRUPTED"]


# --- what the tool says must stay true once writing has begun --------------------------
import os
import signal

import fpv_flasher.execute as execute_mod


def two_block_hex(tmp_path):
    path = tmp_path / f"betaflight_2026.6.2_STM32G474_{BOARD}_06f80064.hex"
    path.write_text(make_hex(FLASH_BASE, bytes(range(200)), (FLASH_BASE + 0x6000, firmware_bytes())))
    return path


def ctrl_c():
    os.kill(os.getpid(), signal.SIGINT)


def test_failed_full_erase_is_not_reported_as_nothing_changed(env, world, hex_file):
    world.set("scenario", "mass_fail")
    result = run_flash(env, FlashOptions(file=hex_file, full_erase=True), FakeUi())
    assert result.outcome is Outcome.FLASH_FAILED
    assert messages_of(result) == ["E_ERASE_INTERRUPTED"]
    assert "Nothing was changed" not in result.messages[0].fix
    assert "MASS_ERASE" in result.messages[0].why  # the real reason, not the status banner
    assert world.get("settings_erased") == "yes"


def test_reason_shown_is_not_the_status_banner(env, world, hex_file):
    world.set("scenario", "vanish")
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert "No error condition" not in result.messages[0].why
    assert "Error during download" in result.messages[0].why


def test_one_ctrl_c_between_blocks_warns_and_the_flash_completes(env, world, tmp_path):
    class Press(FakeUi):
        def progress(self, event):
            super().progress(event)
            if event.label == "Download 1/2" and event.percent == 100 and not self.messages:
                ctrl_c()

    ui = Press()
    result = run_flash(env, FlashOptions(file=two_block_hex(tmp_path)), ui)
    assert result.outcome is Outcome.FLASH_SUCCESS
    assert "W_INTERRUPT_GUARD" in [m.code for m in ui.messages]
    assert len(world.write_calls()) == 2


def test_two_ctrl_c_during_a_write_is_a_failed_flash_not_a_clean_cancel(env, world, tmp_path):
    world.set("scenario", "hang")

    class Press(FakeUi):
        pressed = False

        def progress(self, event):
            if event.stage == "Erase" and event.percent == 100 and not self.pressed:
                self.pressed = True
                ctrl_c()
                ctrl_c()

    result = run_flash(env, FlashOptions(file=two_block_hex(tmp_path)), Press())
    assert result.outcome is Outcome.FLASH_FAILED
    assert messages_of(result) == ["E_CANCELLED_DURING"]
    assert load_record(env.settings)["status"] == "FLASH_FAILED"


def test_ctrl_c_while_waiting_for_restart_keeps_the_result(env, world, hex_file):
    world.set("scenario", "noreset")
    env.settings.reconnect_timeout = 30.0

    ui = FakeUi()
    pressed = []

    def sleep(seconds):
        if Phase.WAITING_FOR_RESTART in ui.phases and not pressed:
            pressed.append(1)
            ctrl_c()

    env.sleep = sleep
    result = run_flash(env, FlashOptions(file=hex_file), ui)
    assert result.outcome is Outcome.TRANSFER_COMPLETE_RESET_UNCONFIRMED
    assert messages_of(result) == ["W_WAIT_STOPPED"]
    assert "complete" in dict(result.lines)["Transfer"]
    assert load_record(env.settings)["status"] == "TRANSFER_COMPLETE_RESET_UNCONFIRMED"


def test_ctrl_c_at_the_flash_prompt_says_the_device_is_in_dfu(env, world, hex_file):
    class Stop(FakeUi):
        def ask_text(self, prompt):
            raise KeyboardInterrupt

    result = run_flash(env, FlashOptions(file=hex_file), Stop())
    assert result.outcome is Outcome.CANCELLED
    assert messages_of(result) == ["I_STOPPED_IN_DFU"]
    assert "DFU mode" in result.messages[0].fix
    assert_nothing_written(world)


def test_ctrl_c_before_dfu_is_passed_on(env, world, hex_file):
    class Stop(FakeUi):
        def confirm(self, question):
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_flash(env, FlashOptions(file=hex_file), Stop())
    assert world.mode == "normal"


def test_serial_trouble_while_the_fc_restarts_is_not_fatal(env, world, hex_file):
    real = env.open_transport
    failures = []

    def flaky(device):
        if world.write_calls() and len(failures) < 2:
            failures.append(1)
            raise OSError(5, "Input/output error")
        return real(device)

    env.open_transport = flaky
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert failures and result.outcome is Outcome.FLASH_SUCCESS


def test_a_problem_in_the_tool_after_writing_still_gives_an_outcome(env, world, hex_file, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(execute_mod, "wait_for_normal", broken)
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.RESULT_UNCERTAIN
    assert messages_of(result) == ["E_WRITE_PHASE_CRASH"]
    assert "complete" in dict(result.lines)["Transfer"]  # what was known is still reported
    assert load_record(env.settings)["status"] == "RESULT_UNCERTAIN"


def test_a_display_problem_does_not_disturb_the_write(env, world, hex_file):
    class Broken(FakeUi):
        def progress(self, event):
            raise OSError("terminal went away")

    result = run_flash(env, FlashOptions(file=hex_file), Broken())
    assert result.outcome is Outcome.FLASH_SUCCESS
    assert world.flashed() == {FLASH_BASE: firmware_bytes()}


def test_dfu_access_is_given_time_to_settle(env, world, hex_file):
    answers = iter([False, False])
    env.can_open_usb = lambda dev: next(answers, True)
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.FLASH_SUCCESS


def test_a_check_that_crashes_is_a_failed_check(env, world, hex_file):
    def broken():
        raise RuntimeError("usb list exploded")

    env.list_usb = broken
    expect_blocked(env, world, FlashOptions(file=hex_file), "device selected", "E_CHECK_CRASHED")


# --- the fixed plan, and what may be claimed afterwards -----------------------------
from fpv_flasher.messages import UserError as _UserError

from conftest import NEW_REVISION


def test_no_plan_without_a_fully_passed_gate():
    gate = Gate()
    gate.add("A", "something", Status.PASS)
    with pytest.raises(PreflightError):       # stage B never ran
        build_plan(gate, None, object(), False, False)
    gate.add("B", "something else", Status.NOT_RUN)
    assert not gate.failed and not gate.passed  # "nothing failed" is not "everything passed"
    with pytest.raises(PreflightError):
        build_plan(gate, None, object(), False, False)


def test_plan_states_exactly_what_is_erased(env, world, tmp_path):
    ui = FakeUi()
    run_flash(env, FlashOptions(file=two_block_hex(tmp_path)), ui)
    plan = dict(ui.plans[0][0])
    # 200 bytes in the first 4 KiB page; 2048 bytes in the page at +0x6000
    assert f"{FLASH_BASE:#010x}-{FLASH_BASE + 0xFFF:#010x}" in plan["Erase"]
    assert f"{FLASH_BASE + 0x6000:#010x}-{FLASH_BASE + 0x6FFF:#010x}" in plan["Erase"]
    assert "not defined by the file" in plan["Erase"]
    assert "outside the erased ranges" in plan["Left untouched"]


def test_merged_blocks_are_announced(env, world, tmp_path):
    path = tmp_path / "two.hex"
    path.write_text(make_hex(FLASH_BASE, b"\x11" * 64, (FLASH_BASE + 0x100, b"\x22" * 64)))
    ui = FakeUi()
    run_flash(env, FlashOptions(file=path), ui)
    assert any("share an erase page" in str(w) for w in ui.plans[0][2])


def test_blocked_unusual_page_layout(env, world, hex_file):
    world.set("layout", "@Internal Flash  /0x00400000/100*03Kg")  # 3 KiB pages: not a power of two
    expect_blocked(env, world, FlashOptions(file=hex_file), "fits", "E_LAYOUT_UNUSUAL")


def test_reflashing_the_same_build_is_not_called_confirmed(env, world, hex_file):
    world.set("version", "26.6.2")
    world.set("revision", NEW_REVISION)
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.WRITTEN_IDENTITY_UNVERIFIED
    assert messages_of(result) == ["W_IDENTITY_UNVERIFIED"]
    assert "same version and revision" in dict(result.lines)["Firmware identity"]


SAME_KEY = "0123456789abcdef0123456789abcdef"


def _same_build_file(tmp_path, key: str = SAME_KEY):
    path = tmp_path / f"betaflight_2026.6.2_STM32G474_{BOARD}_06f80064.hex"
    path.write_text(make_hex(FLASH_BASE, firmware_bytes() + key.encode() + b"\x00"))
    return path


def _running_the_new_build(world, key: str = SAME_KEY):
    world.set("version", "26.6.2")
    world.set("revision", NEW_REVISION)
    world.build_options, world.build_key = (4097, 4098), key


def test_reflashing_the_same_build_is_confirmed_when_the_file_is_that_build(env, world, tmp_path):
    _running_the_new_build(world)
    result = run_flash(env, FlashOptions(file=_same_build_file(tmp_path)), FakeUi())
    assert result.outcome is Outcome.FLASH_SUCCESS
    assert "the same build as before" in dict(result.lines)["Firmware identity"]
    same = next(m for m in result.messages if m.code == "I_SAME_BUILD")
    assert "sensors detected are the same" in same.why and "settings are the same" in same.why


def test_the_installed_build_is_named_and_flashed_again_only_when_agreed(env, world, tmp_path):
    _running_the_new_build(world)
    ui = FakeUi()
    result = run_flash(env, FlashOptions(file=_same_build_file(tmp_path)), ui)
    assert [q.key for q in ui.questions] == ["reflash_same_build", "confirm_flash"]
    assert "already on the flight controller" in ui.questions[0].text
    assert status_of(result.checks, "Already installed") is Status.PASS
    assert result.outcome is Outcome.FLASH_SUCCESS and len(world.write_calls()) == 1

    declined = FakeUi(confirm=False)
    result = run_flash(env, FlashOptions(file=_same_build_file(tmp_path)), declined)
    assert result.outcome is Outcome.CANCELLED and declined.asked_typed == 0
    assert len(world.write_calls()) == 1  # nothing more was written


def test_the_dry_run_says_the_build_is_already_installed(env, world, tmp_path):
    _running_the_new_build(world)
    result = run_flash(env, FlashOptions(file=_same_build_file(tmp_path), dry_run=True), FakeUi())
    assert "is in the file" in next(c.detail for c in result.checks if c.name == "Already installed")
    assert_nothing_written(world)


def test_another_build_or_version_is_not_called_installed(env, world, tmp_path, hex_file):
    ui = FakeUi()
    run_flash(env, FlashOptions(file=hex_file), ui)
    _running_the_new_build(world, "f" * 32)
    run_flash(env, FlashOptions(file=_same_build_file(tmp_path)), ui)
    assert "reflash_same_build" not in [q.key for q in ui.questions]


def test_a_same_build_flash_says_when_the_settings_are_not_the_same(env, world, tmp_path):
    _running_the_new_build(world)
    world.next_settings_lines = ["set osd_units = METRIC"]
    result = run_flash(env, FlashOptions(file=_same_build_file(tmp_path)), FakeUi())
    assert result.outcome is Outcome.FLASH_SUCCESS
    assert [m.code for m in result.messages if m.code in ("I_SAME_BUILD", "W_SETTINGS_CHANGED")] == [
        "W_SETTINGS_CHANGED", "I_SAME_BUILD"]
    assert "NOT the same" in next(m for m in result.messages if m.code == "I_SAME_BUILD").why


def test_a_newer_version_is_not_called_the_same(env, world, hex_file):
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert "I_SAME_BUILD" not in messages_of(result)


def test_same_version_from_another_build_is_not_called_confirmed(env, world, tmp_path):
    _running_the_new_build(world, "f" * 32)
    result = run_flash(env, FlashOptions(file=_same_build_file(tmp_path)), FakeUi())
    assert result.outcome is Outcome.WRITTEN_IDENTITY_UNVERIFIED


def test_reflashing_the_same_build_with_readback_is_confirmed(env, world, hex_file):
    world.set("version", "26.6.2")
    world.set("revision", NEW_REVISION)
    result = run_flash(env, FlashOptions(file=hex_file, readback=True), FakeUi())
    assert result.outcome is Outcome.FLASH_SUCCESS
    assert "read back" in dict(result.lines)["Firmware identity"]


def test_a_file_that_says_nothing_about_itself_cannot_be_confirmed(env, world, tmp_path):
    path = tmp_path / "custom.bin"
    path.write_bytes(firmware_bytes(revision="0000000"))
    result = run_flash(env, FlashOptions(file=path), FakeUi())
    assert result.outcome is Outcome.WRITTEN_IDENTITY_UNVERIFIED


def test_unconfirmed_write_without_restart_does_not_say_written(env, world, hex_file):
    world.set("scenario", "exit0_silent")
    real = world.list_serial
    env.list_serial = lambda: [] if world.write_calls() else real()  # never comes back
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.RESULT_UNCERTAIN
    assert messages_of(result) == ["W_UNCONFIRMED_NO_RESTART"]
    assert "was written" not in result.messages[0].what


def test_device_swapped_while_the_prompt_waited(env, world, hex_file):
    class Swap(FakeUi):
        def ask_text(self, prompt):
            listed = world.list_usb()
            listed[0].serial = "SOMEONE_ELSE"
            env.list_usb = lambda: listed
            return super().ask_text(prompt)

    with pytest.raises(_UserError) as err:
        run_flash(env, FlashOptions(file=hex_file), Swap())
    assert err.value.code == "E_DFU_GONE"
    assert_nothing_written(world)


def test_blocked_when_the_usb_port_is_unknown(env, world, hex_file):
    port = world.list_serial()[0]
    port.port_path = ""
    env.list_serial = lambda: [port]
    expect_blocked(env, world, FlashOptions(file=hex_file), "device selected", "E_NO_USB_PATH")
    assert world.mode == "normal" and world.cli_entered == 0


def test_blocked_when_dfu_util_does_not_run(env, world, hex_file, tmp_path):
    broken = tmp_path / "broken-dfu-util"
    broken.write_text("#!/bin/sh\necho 'error while loading shared libraries' >&2\nexit 127\n")
    broken.chmod(0o755)
    env.settings.dfu_util = str(broken)
    expect_blocked(env, world, FlashOptions(file=hex_file), "dfu-util", "E_DFU_UTIL_BROKEN")
    assert world.cli_entered == 0


def test_naming_a_port_leaves_other_serial_devices_alone(env, world, hex_file):
    opened = []
    real = env.open_transport
    one = world.list_serial

    def spy(device):
        opened.append(device)
        return real(device)

    env.open_transport = spy
    env.list_serial = lambda: one() + [type(one()[0])("someone-elses-printer", "9-2", "1234", "5678", "X", "Other", True)]
    run_flash(env, FlashOptions(file=hex_file, port_path="9-1", dry_run=True), FakeUi())
    assert opened and "someone-elses-printer" not in opened


# --- --sudo, end to end with a stand-in sudo -------------------------------------------
@pytest.fixture
def fake_sudo(tmp_path, monkeypatch):
    """A `sudo` that asks no password and runs the command as this user, logging each call."""
    import sys

    folder = tmp_path / "sudo-bin"
    folder.mkdir()
    log_file = tmp_path / "sudo.log"
    script = folder / "sudo"
    script.write_text(f"""#!{sys.executable}
import os, sys
args = sys.argv[1:]
open({str(log_file)!r}, "a").write(" ".join(args) + "\\n")
if os.path.exists({str(tmp_path / "sudo-expired")!r}) and "-n" in args:
    sys.stderr.write("sudo: a password is required\\n"); sys.exit(1)
args = [a for a in args if a != "-n"]
if args == ["-v"]:
    sys.exit(0)
os.execvp(args[0], args)
""")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(system, "check_safe_for_sudo", lambda binary: None)
    return log_file


def test_sudo_flash_runs_only_dfu_util_through_sudo(env, world, hex_file, fake_sudo):
    world.usb_accessible = False  # this user may not open the device; sudo may
    ui = FakeUi()
    result = run_flash(env, FlashOptions(file=hex_file, sudo=True), ui)
    assert result.outcome is Outcome.FLASH_SUCCESS
    calls = fake_sudo.read_text().splitlines()
    assert calls[0] == "-v"                                # asked once, up front
    assert any(c.startswith("-n -v") for c in calls)       # re-checked after the confirmation
    tool_calls = [c for c in calls if c not in ("-v", "-n -v")]
    assert tool_calls and all(c.split()[1] == env.settings.dfu_util for c in tool_calls)
    assert ui.plans[0][1].startswith("sudo -n ")           # the command shown is the command run


def test_sudo_that_expired_at_the_prompt_blocks_the_write(env, world, hex_file, fake_sudo, tmp_path):
    class Slow(FakeUi):
        def ask_text(self, prompt):
            (tmp_path / "sudo-expired").write_text("")
            return super().ask_text(prompt)

    with pytest.raises(_UserError) as err:
        run_flash(env, FlashOptions(file=hex_file, sudo=True), Slow())
    assert err.value.code == "E_SUDO"
    assert_nothing_written(world)


def test_sudo_refused_while_listing_is_not_called_unplugged(env, world, hex_file, fake_sudo, tmp_path):
    class Expire(FakeUi):
        def confirm(self, question):
            (tmp_path / "sudo-expired").write_text("")
            return True

    ui = Expire()
    with pytest.raises(PreflightError):
        run_flash(env, FlashOptions(file=hex_file, sudo=True), ui)
    failed = [c.message.code for c in ui.reports[-1] if c.status is Status.FAIL]
    assert failed == ["E_SUDO"]
    assert_nothing_written(world)


# --- families, history, known devices ---------------------------------------------------
from fpv_flasher import records


def test_the_word_typed_says_when_there_is_no_backup(env, world, hex_file):
    ui = FakeUi()
    run_flash(env, FlashOptions(file=hex_file), ui)
    assert ui.word == CONFIRM_WORD
    world.set("mode", "dfu")
    ui = FakeUi()
    run_flash(env, FlashOptions(file=hex_file), ui)
    assert ui.word == CONFIRM_WORD_BLIND


@pytest.mark.parametrize("typed", [CONFIRM_WORD, "flash without backup", "yes", ""])
def test_only_the_exact_phrase_confirms_a_flash_without_backup(env, world, hex_file, typed):
    world.set("mode", "dfu")
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi(typed=typed))
    assert result.outcome is Outcome.CANCELLED
    assert_nothing_written(world)


def test_a_user_interface_cannot_confirm_without_the_typed_text(env, world, hex_file):
    class Eager(FakeUi):
        def ask_text(self, prompt):
            return None  # no answer at all

    result = run_flash(env, FlashOptions(file=hex_file), Eager())
    assert result.outcome is Outcome.CANCELLED
    assert_nothing_written(world)


def test_every_finished_flash_is_added_to_the_history(env, world, hex_file):
    run_flash(env, FlashOptions(file=hex_file), FakeUi())
    world.set("scenario", "vanish")
    run_flash(env, FlashOptions(file=hex_file), FakeUi())
    run_flash(env, FlashOptions(file=hex_file), FakeUi(typed=False))  # cancelled before writing: not a flash
    entries = records.load_history(env.settings)
    assert [e["status"] for e in entries] == ["FLASH_SUCCESS", "FLASH_FAILED"]
    first = entries[0]
    assert first["schema"] == records.SCHEMA and first["board_after"] == BOARD
    assert first["firmware_before"].endswith("2025.12.2") and first["firmware_after"].endswith("2026.6.2")
    assert first["blocks"][0]["address"] == f"{FLASH_BASE:#010x}" and first["backup"]
    assert entries[1]["codes"] == ["E_FLASH_INTERRUPTED"]


def test_a_different_dfu_device_on_the_same_port_is_noticed(env, world, hex_file):
    run_flash(env, FlashOptions(file=hex_file), FakeUi())  # verified: the pair is remembered
    assert records.remembered_dfu_serial(env.settings, "FAKESERIAL01") == "FAKESERIAL01"
    records.remember_device(env.settings, "FAKESERIAL01", "A_DIFFERENT_CHIP", BOARD)
    ui = FakeUi(typed=False)
    result = run_flash(env, FlashOptions(file=hex_file), ui)
    assert status_of(result.checks, "Same device") is Status.WARN
    assert any(getattr(w, "code", "") == "W_DFU_SERIAL_CHANGED" for w in ui.plans[0][2])


def test_firmware_without_a_known_dfu_command_is_asked_for_by_hand(env, world, hex_file):
    world.variant = b"XYZW"
    ui = FakeUi()
    with pytest.raises(_UserError) as err:
        run_flash(env, FlashOptions(file=hex_file), ui)
    assert err.value.code == "E_NOT_IN_DFU" and "I_MANUAL_DFU" in [m.code for m in ui.messages]
    assert world.mode == "normal"  # no restart command was guessed


def test_old_prepared_images_are_pruned_but_never_the_one_in_use(env, world, hex_file):
    from fpv_flasher.firmware import store_part

    # The image this flash will use is already in the cache and is the oldest file there:
    # only the rule "never the one in use" keeps it.
    in_use = store_part(firmware_bytes(), env.settings.image_dir)
    os.utime(in_use, (0, 0))
    for index in range(30):
        stale = env.settings.image_dir / f"{index:064x}.bin"
        stale.write_bytes(b"old")
        os.utime(stale, (index + 1, index + 1))
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.FLASH_SUCCESS
    assert in_use.is_file()
    assert len(list(env.settings.image_dir.glob("*.bin"))) == 20


# --- settings after the flash ---------------------------------------------------
def test_settings_are_compared_with_the_backup_after_the_flash(env, world, hex_file):
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.FLASH_SUCCESS and result.state("configuration") == "unchanged"
    assert "all 2 settings lines" in dict(result.lines)["Configuration"]
    assert world.cli_entered == 2  # once for the backup, once to read them again
    saved = list(env.settings.backup_dir.glob("*/after_flash_diff_all.txt"))
    assert len(saved) == 1 and "gyro_lpf1_static_hz" in saved[0].read_text()


def test_changed_settings_are_reported_but_the_flash_stays_what_it_was(env, world, hex_file):
    world.next_settings_lines = ["set osd_units = METRIC"]
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.FLASH_SUCCESS and result.state("configuration") == "changed"
    changed = next(m for m in result.messages if m.code == "W_SETTINGS_CHANGED")
    assert "gyro_lpf1_static_hz" in changed.why and "osd_units" in changed.why
    assert "after_flash_diff_all.txt" in changed.fix


def test_settings_that_cannot_be_read_again_are_not_called_unchanged(env, world, hex_file, monkeypatch):
    import types

    from fpv_flasher import aftercheck

    def silent(*_):
        raise _UserError("E_BACKUP_FAILED", detail="no answer")
    monkeypatch.setattr(aftercheck, "backup_mod", types.SimpleNamespace(open_session=silent))
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.FLASH_SUCCESS and result.state("configuration") == "not_checked"
    assert "did not answer" in dict(result.lines)["Configuration"]


def test_only_lines_that_set_something_are_compared():
    from fpv_flasher.aftercheck import describe, differences

    before = "# Betaflight 1\nset a = 1\n\nset b = 2\nsave\n"
    assert differences(before, "# Betaflight 2\r\nset a = 1\r\nset b = 2\r\nsave\r\n") == ([], [], 3)
    gone, came, total = differences(before, "set a = 1\nset c = 3\nsave\n")
    assert (gone, came, total) == (["set b = 2"], ["set c = 3"], 3)
    assert "1 of the 3" in describe(gone, came, total)
