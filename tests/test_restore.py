"""Putting settings back from a backup: shown first, asked first, stored only by the last command."""

from __future__ import annotations

import json
import re

import pytest

from fpv_flasher import cli, ops
from fpv_flasher import restore as restore_mod
from fpv_flasher.messages import UserError

from conftest import BOARD, FakeFc

SAVED = ["set gyro_lpf1_static_hz = 0", "set osd_units = METRIC"]
CHANGED = ["set gyro_lpf1_static_hz = 250", "set osd_units = METRIC"]


def _none(candidates):
    return None


@pytest.fixture
def saved(env, world):
    """A backup of SAVED, after which the flight controller's settings became CHANGED."""
    world.settings_lines = list(SAVED)
    directory = ops.take_backup(env, None, False, _none).directory
    world.settings_lines = list(CHANGED)
    return directory


def _restore(env, backup_dir=None, confirm=True, keep_rest=False, seen=None):
    def ask(preview):
        if seen is not None:
            seen.append(preview)
        return confirm

    return ops.restore_settings(env, None, _none, backup_dir, ops.default_backup, ask, lambda rejected: keep_rest)


def test_a_restore_puts_the_backup_back_and_reads_it_back(env, world, saved):
    seen = []
    result = _restore(env, seen=seen)
    assert result.state == restore_mod.RESTORED and world.saves == 1
    assert world.settings_lines == SAVED and result.sent == len(SAVED) and result.rejected == []
    preview = seen[0]
    assert preview.backup.directory == saved and preview.missing == [SAVED[0]] and preview.extra == [CHANGED[0]]
    assert not preview.other_firmware and not preview.other_unit
    # The settings it replaced were saved first, marked as such, and what was read back is next to them.
    before = result.safety_backup
    assert before != saved and CHANGED[0] in (before / "diff_all.txt").read_text()
    assert json.loads((before / "metadata.json").read_text())["made"] == restore_mod.BEFORE_RESTORE
    assert SAVED[0] in result.after_file.read_text() and result.after_file.parent == before


def test_the_copy_a_restore_saves_is_not_the_next_default(env, world, saved):
    _restore(env)
    offered = ops.saved_backups(env, BOARD)
    assert len(offered) == 2 and offered[0].before_restore
    assert ops.default_backup(offered).directory == saved
    assert ops.default_backup([offered[0]]) is offered[0]  # nothing else: the newest


def test_going_back_to_the_settings_from_before_the_restore(env, world, saved):
    first = _restore(env)
    again = _restore(env, backup_dir=first.safety_backup)
    assert again.state == restore_mod.RESTORED and world.settings_lines == CHANGED


def test_nothing_is_sent_when_the_settings_are_already_those_of_the_backup(env, world, saved):
    world.settings_lines = list(SAVED)
    asked = []
    result = _restore(env, seen=asked)
    assert result.state == restore_mod.ALREADY and asked == [] and world.saves == 0


def test_saying_no_changes_nothing(env, world, saved):
    result = _restore(env, confirm=False)
    assert result.state == restore_mod.CANCELLED and world.saves == 0 and world.settings_lines == CHANGED


def test_a_refused_line_stops_the_restore_unless_the_rest_is_wanted(env, world, saved):
    world.rejected_lines = {SAVED[1]}
    result = _restore(env)
    assert result.state == restore_mod.NOT_SAVED and world.saves == 0 and world.settings_lines == CHANGED
    assert [item.line for item in result.rejected] == [SAVED[1]] and "ERROR" in result.rejected[0].answer


def test_keeping_the_rest_stores_it_and_says_what_differs(env, world, saved):
    world.settings_lines = ["set gyro_lpf1_static_hz = 250"]
    world.rejected_lines = {SAVED[1]}
    result = _restore(env, keep_rest=True)
    assert result.state == restore_mod.DIFFERS and world.saves == 1
    assert world.settings_lines == [SAVED[0]] and SAVED[1] in result.detail


def test_a_backup_from_another_board_is_refused(env, world, saved):
    world.board = "OTHERBOARD"
    with pytest.raises(UserError) as error:
        _restore(env, backup_dir=saved)
    assert error.value.code == "E_RESTORE_OTHER_BOARD" and world.saves == 0 and world.cli_entered == 1
    with pytest.raises(UserError) as error:  # and none is offered for it
        _restore(env)
    assert error.value.code == "E_NO_BACKUP"


def test_a_backup_that_was_changed_on_disk_is_refused(env, world, saved, tmp_path):
    (saved / "diff_all.txt").write_text("set motor_pwm_protocol = DSHOT600\nsave\n")
    with pytest.raises(UserError) as error:
        _restore(env)
    assert error.value.code == "E_RESTORE_BACKUP_UNUSABLE" and world.saves == 0
    with pytest.raises(UserError) as error:
        _restore(env, backup_dir=tmp_path)
    assert error.value.code == "E_RESTORE_BACKUP_UNUSABLE"


def test_no_restore_in_dfu_mode_or_for_firmware_whose_commands_are_not_known(env, world, saved):
    world.variant = b"XXXX"
    with pytest.raises(UserError) as error:
        _restore(env)
    assert error.value.code == "E_RESTORE_UNSUPPORTED" and world.saves == 0
    world.set("mode", "dfu")
    with pytest.raises(UserError) as error:
        _restore(env)
    assert error.value.code == "E_RESTORE_IN_DFU"


def test_a_lost_connection_while_sending_stores_nothing(env, world, saved):
    class Dying(FakeFc):
        def write(self, data: bytes) -> None:
            if data.startswith(SAVED[1].encode()):
                raise OSError("device disconnected")
            super().write(data)

    env.open_transport = lambda device: Dying(world)
    with pytest.raises(UserError) as error:
        _restore(env)
    assert error.value.code == "E_RESTORE_INTERRUPTED" and world.saves == 0 and world.settings_lines == CHANGED


def test_a_backup_made_with_other_firmware_or_from_another_unit_is_said_so(env, world, saved):
    data = json.loads((saved / "metadata.json").read_text())
    data["identity"]["version"], data["usb_serial"] = "4.4.0", "ANOTHERUNIT"
    (saved / "metadata.json").write_text(json.dumps(data))
    seen = []
    _restore(env, confirm=False, seen=seen)
    assert seen[0].other_firmware and seen[0].other_unit


def _plain(shown: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", shown)


def test_the_restore_command_shows_the_changes_asks_and_reports(terminal, world, saved):
    result, shown, _ = terminal("restore", typed="y\n")
    shown = _plain(shown)
    assert result.exit_code == 0 and result.exception is None, shown
    assert world.settings_lines == SAVED
    assert shown.index("will be set") < shown.index(SAVED[0]) < shown.index("Settings restored and read back")
    assert "To go back to them: fpv-flasher restore --backup" in shown.replace("\n", "")
    # Now there are two backups: it asks which, and offers the one that is not its own copy.
    world.settings_lines = list(CHANGED)
    result, shown, _ = terminal("restore", typed="\ny\n")
    assert result.exit_code == 0 and "saved by an earlier restore" in _plain(shown) and world.settings_lines == SAVED


def test_the_restore_command_says_no_change_and_refusals(terminal, world, saved):
    result, shown, _ = terminal("restore", typed="n\n")
    assert result.exit_code == 1 and "Nothing was changed" in shown and world.settings_lines == CHANGED
    world.rejected_lines = {SAVED[0]}
    result, shown, _ = terminal("restore", "--backup", str(saved), typed="y\nn\n")
    shown = _plain(shown)
    assert result.exit_code == 1 and "did not accept 1 line:" in shown and "Nothing was stored" in shown
    assert world.saves == 0
    world.board = "OTHERBOARD"
    result, shown, _ = terminal("restore", "--backup", str(saved))
    assert result.exit_code == 1 and "E_RESTORE_OTHER_BOARD" in shown


def test_the_menu_offers_the_restore(terminal, world, saved, monkeypatch):
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    number = [key for key, _, _ in cli._MENU].index("restore") + 1
    result, shown, _ = terminal(typed=f"{number}\ny\nq\n")
    assert result.exit_code == 0 and world.settings_lines == SAVED
    assert _plain(shown).count("What would you like to do?") == 2


def test_json_restore_sends_the_preview_before_the_question(env, world, saved, monkeypatch):
    from typer.testing import CliRunner

    monkeypatch.setattr(cli, "make_env", lambda: env)
    monkeypatch.setitem(cli.state, "json", False)  # put back when the test ends
    result = CliRunner().invoke(cli.app, ["--json", "restore"], input="yes\n")
    events = [json.loads(line) for line in result.output.splitlines()]
    kinds = [event["event"] for event in events]
    assert result.exit_code == 0 and kinds == ["restore_preview", "question", "result"], events
    assert events[0]["missing"] == [SAVED[0]] and events[1]["key"] == "confirm_restore"
    assert events[2]["state"] == "restored" and events[2]["lines_sent"] == len(SAVED) and world.settings_lines == SAVED
