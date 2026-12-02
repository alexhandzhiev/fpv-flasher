"""The wizard and the manual menu: one list of steps, taken in order or picked one at a time."""

from __future__ import annotations

import re

from typer.testing import CliRunner

from fpv_flasher import cli, guided
from fpv_flasher.classify import Outcome
from fpv_flasher.model import FlashOptions

from conftest import BOARD, FLASH_BASE, FakeUi, firmware_bytes, make_hex

ALL_YES = "y\n" * 6 + "FLASH\n"


def _marks(shown: str) -> list[str]:
    """The marks of the last step list that was shown."""
    last = re.sub(r"\x1b\[[0-9;]*m", "", shown[shown.rindex("Steps"):])
    rows = [line.split() for line in last.splitlines()]
    return [row[0] for row in rows if len(row) > 1 and row[1].rstrip(".").isdigit()][:len(guided.STEPS)]


def test_the_wizard_takes_every_step_in_order_and_ticks_it(terminal, hex_file, world):
    result, shown, _ = terminal("wizard", "--file", str(hex_file), typed=ALL_YES)
    assert result.exit_code == 0 and result.exception is None, shown
    assert world.flashed() == {FLASH_BASE: firmware_bytes()}
    assert _marks(shown) == ["✔"] * len(guided.STEPS)
    assert "FLASH_SUCCESS" in shown and "Before you fly" in shown
    for number, step in enumerate(guided.STEPS[:-1], 1):
        assert f"Step {number} of 8: {step.title}" in shown
    assert world.cli_entered == 2  # the backup, and the settings read again afterwards


def test_saying_no_in_the_wizard_stops_it_with_nothing_written(terminal, hex_file, world):
    result, shown, _ = terminal("wizard", "--file", str(hex_file), typed="y\ny\ny\ny\nn\n")
    assert result.exit_code == 1 and world.write_calls() == [] and world.mode == "normal"
    assert _marks(shown) == ["✔"] * 4 + ["○"] * 4
    assert "Nothing was written. The flight controller is restarting normally." in shown


def test_the_wizard_stops_in_dfu_mode_when_the_word_is_not_typed(terminal, hex_file, world):
    result, shown, _ = terminal("wizard", "--file", str(hex_file), typed="y\n" * 6 + "nope\n")
    assert result.exit_code == 1 and world.write_calls() == [] and world.mode == "dfu"
    assert "still in DFU mode and nothing was written" in shown


def test_a_failed_step_is_marked_and_can_be_left(terminal, world, tmp_path):
    path = tmp_path / "betaflight_2026.6.2_STM32G474_OTHERBOARD_06f80064.hex"
    path.write_text(make_hex(FLASH_BASE, firmware_bytes("OTHERBOARD")))
    result, shown, _ = terminal("wizard", "--file", str(path), typed="y\ny\ny\nn\n")
    assert result.exit_code == 1 and world.write_calls() == []
    assert "E_TARGET_MISMATCH" in shown and "Try this step again?" in shown
    assert _marks(shown) == ["✔", "✔", "✘"] + ["○"] * 5
    assert "Nothing was changed on the flight controller." in shown


def test_the_manual_menu_does_the_step_picked_and_refuses_one_that_rests_on_another(terminal, hex_file, world):
    typed = "7\n" + "5\n" + "".join(f"{n}\ny\n" for n in range(1, 7)) + "8\n" + "7\nFLASH\n"
    result, shown, _ = terminal("manual", "--file", str(hex_file), typed=typed)
    assert result.exit_code == 0 and result.exception is None, shown
    assert "Write the firmware: not now." in shown and "First do: Check the flight controller in DFU mode." in shown
    assert "Restart into DFU mode: not now." in shown and "First do: Back up the settings." in shown
    assert "It runs by itself right after the firmware is written" in shown
    assert world.flashed() == {FLASH_BASE: firmware_bytes()}
    assert _marks(shown) == ["✔"] * len(guided.STEPS) and "FLASH_SUCCESS" in shown


def test_leaving_the_manual_menu_changes_nothing(terminal, hex_file, world):
    result, shown, _ = terminal("manual", "--file", str(hex_file), typed="1\ny\nx\n99\nq\n")
    assert result.exit_code == 1 and world.write_calls() == [] and world.cli_entered == 0
    assert _marks(shown) == ["✔"] + ["○"] * 7 and "Type a number from 1 to 8" in shown


def test_saying_no_to_a_step_in_the_manual_menu_leaves_it_undone(terminal, hex_file, world):
    result, shown, _ = terminal("manual", "--file", str(hex_file), typed="1\nn\nq\n")
    assert _marks(shown) == ["○"] * 8 and world.cli_entered == 0


def test_doing_an_early_step_again_unticks_the_later_ones(env, world, hex_file):
    with guided.Guide(env, FakeUi(), lambda found: found[0], file=hex_file) as guide:
        for key in ("find", "firmware", "check", "backup"):
            guide.run(key)
        assert guide.next_step().key == "dfu" and guide.blocked("backup") == "Already done."
        guide.run("firmware")
        assert [guide.status(step.key) for step in guided.STEPS][:4] == ["done", "done", "todo", "todo"]
        assert guide.next_step().key == "check"
        for key in ("check", "backup", "dfu"):
            guide.run(key)
        assert "DFU mode now" in guide.blocked("find") and guide.in_dfu
        assert "still in DFU mode" in guide.leaving_note()
    assert world.write_calls() == []


def test_both_paths_run_the_steps_the_flash_command_runs(env, world, hex_file):
    ui = FakeUi()
    with guided.Guide(env, ui, lambda found: found[0], FlashOptions(file=hex_file), file=hex_file) as guide:
        while (step := guide.next_step()) is not None:
            guide.run(step.key)
        assert guide.finished and guide.result.outcome is Outcome.FLASH_SUCCESS
    assert [question.key for question in ui.questions] == ["confirm_flash"]  # the front end asks the rest
    assert {check.name for check in guide.result.checks} >= {"Settings backup saved and re-read",
                                                             "Firmware matches the board"}
    assert BOARD in guide.marks["find"].note


def test_a_flight_controller_already_in_dfu_mode_skips_the_backup_and_the_restart(env, world, hex_file):
    world.set("mode", "dfu")
    with guided.Guide(env, FakeUi(), lambda found: found[0], file=hex_file) as guide:
        for key in ("find", "firmware", "check"):
            guide.run(key)
        assert guide.status("backup") == guide.status("dfu") == guided.NOT_NEEDED
        assert guide.next_step().key == "dfu_check" and "already in DFU mode" in guide.blocked("backup")
    assert world.write_calls() == []


def test_the_wizard_refuses_json_mode(env, hex_file, monkeypatch):
    monkeypatch.setattr(cli, "make_env", lambda: env)
    monkeypatch.setitem(cli.state, "json", False)  # put back afterwards: the option sets it for the process
    result = CliRunner().invoke(cli.app, ["--json", "wizard", "--file", str(hex_file)])
    assert result.exit_code == 1 and "E_NEEDS_TERMINAL" in result.output
