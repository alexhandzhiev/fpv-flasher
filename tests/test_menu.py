"""Plain `fpv-flasher`: a start menu on a terminal, the help everywhere else."""

from __future__ import annotations

import re

import pytest

from fpv_flasher import cli

from conftest import FLASH_BASE, firmware_bytes
from test_guided import ALL_YES


def _plain(shown: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", shown)


@pytest.fixture
def at_a_terminal(monkeypatch):
    monkeypatch.setattr(cli, "_interactive", lambda: True)


def test_without_a_terminal_plain_start_shows_the_help(terminal, world):
    result, shown, _ = terminal(typed="1\n")
    assert result.exit_code == 0
    shown = _plain(shown)
    assert "Usage" in result.output and "Before you start" in shown  # the help is printed by the framework
    assert "What would you like to do?" not in shown and world.write_calls() == []


def test_the_menu_lists_every_choice_and_q_leaves(terminal, at_a_terminal, world):
    result, shown, _ = terminal(typed="q\n")
    assert result.exit_code == 0 and result.exception is None, shown
    for _, title, _ in cli._MENU:
        assert title in shown
    assert world.write_calls() == [] and world.cli_entered == 0


def test_a_wrong_answer_is_asked_again(terminal, at_a_terminal):
    result, shown, _ = terminal(typed="x\n99\nq\n")
    assert result.exit_code == 0
    assert shown.count(f"Type a number from 1 to {len(cli._MENU)}, or q.") == 2


def test_the_file_choice_asks_for_the_file_and_runs_the_wizard(terminal, at_a_terminal, hex_file, world, tmp_path):
    number = [key for key, _, _ in cli._MENU].index("file") + 1
    typed = f"{number}\n{tmp_path / 'missing.hex'}\n{hex_file}\n" + ALL_YES
    result, shown, _ = terminal(typed=typed)
    assert result.exit_code == 0 and result.exception is None, shown
    assert "There is no file at" in shown
    assert world.flashed() == {FLASH_BASE: firmware_bytes()} and "FLASH_SUCCESS" in shown


def test_no_file_goes_back_to_the_menu(terminal, at_a_terminal, world):
    number = [key for key, _, _ in cli._MENU].index("file") + 1
    result, shown, _ = terminal(typed=f"{number}\n\nq\n")
    assert result.exit_code == 0 and shown.count("What would you like to do?") == 2
    assert world.write_calls() == []


def test_looking_at_something_comes_back_to_the_menu(terminal, at_a_terminal, world):
    keys = [key for key, _, _ in cli._MENU]
    typed = f"{keys.index('detect') + 1}\n{keys.index('help') + 1}\nq\n"
    result, shown, _ = terminal(typed=typed)
    assert result.exit_code == 0 and result.exception is None, shown
    shown = _plain(shown)
    assert shown.count("What would you like to do?") == 3
    assert "Connected devices" in shown and "Usage" in result.output
    assert world.write_calls() == []


def test_json_mode_never_shows_the_menu(terminal, at_a_terminal, monkeypatch):
    monkeypatch.setitem(cli.state, "json", False)  # put back afterwards: the option sets it for the process
    result, shown, _ = terminal("--json", typed="1\n")
    assert result.exit_code == 0 and "What would you like to do?" not in shown
