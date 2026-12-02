"""A flight controller that only shows up in DFU mode: found, matched with what worked, flashed."""

from __future__ import annotations

import re

import pytest

from fpv_flasher import cli, ops

from conftest import FLASH_BASE, firmware_bytes
from test_guided import ALL_YES

BLIND = "y\n" * 4 + "FLASH WITHOUT BACKUP\n"  # find, firmware, check, DFU check; then the word for the write


def _plain(shown: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", shown)


@pytest.fixture
def flashed_before(terminal, hex_file, world):
    """One verified flash from this computer, after which the flight controller is stuck in DFU mode."""
    result, shown, _ = terminal("wizard", "--file", str(hex_file), typed=ALL_YES)
    assert result.exit_code == 0, shown
    for path in world.root.glob("flashed_*.bin"):
        path.unlink()
    world.set("mode", "dfu")
    return hex_file


def test_rescue_offers_the_firmware_verified_on_this_flight_controller(terminal, world, env, flashed_before):
    offer = ops.rescue_offer(env, world.list_usb()[0].serial)
    assert offer.file == flashed_before and offer.version and offer.flashed
    result, shown, _ = terminal("rescue", typed="y\n" + BLIND)
    shown = _plain(shown)
    assert result.exception is None, shown
    assert "The last firmware this computer verified on this flight controller" in shown
    assert world.flashed() == {FLASH_BASE: firmware_bytes()}


def test_the_file_is_found_again_by_its_checksum_when_it_was_moved(env, world, flashed_before):
    env.settings.firmware_dir.mkdir(parents=True, exist_ok=True)
    moved = flashed_before.rename(env.settings.firmware_dir / "renamed.hex")
    assert ops.rescue_offer(env, world.list_usb()[0].serial).file == moved
    moved.write_text("something else")
    assert ops.rescue_offer(env, world.list_usb()[0].serial).file is None


def test_another_flight_controller_is_offered_nothing(env, world, flashed_before):
    offer = ops.rescue_offer(env, "SOMEOTHERSERIAL")
    assert offer.file is None and offer.board == ""
    assert ops.rescue_offer(env, "").file is None


def test_without_a_record_rescue_asks_for_a_file(terminal, world, hex_file):
    world.set("mode", "dfu")
    result, shown, _ = terminal("rescue", typed="\n")
    shown = _plain(shown)
    assert result.exit_code == 1 and "no record of this flight controller" in shown
    assert "Nothing was changed" in shown and world.write_calls() == []
    result, shown, _ = terminal("rescue", typed=f"{hex_file}\n" + BLIND)
    assert world.flashed() == {FLASH_BASE: firmware_bytes()}, _plain(shown)


def test_a_flight_controller_that_answers_needs_no_rescue(terminal, world):
    result, shown, _ = terminal("rescue")
    assert result.exit_code == 0 and "nothing needs rescuing" in _plain(shown).replace("\n", " ")
    assert world.write_calls() == [] and world.cli_entered == 0


def test_rescue_waits_for_dfu_mode_and_says_how_to_get_there(terminal, world, env, hex_file):
    world.set("mode", "gone")
    naps = []

    def sleep(seconds):
        naps.append(seconds)
        if len(naps) == 3:
            world.set("mode", "dfu")  # the user plugged it in with BOOT held

    env.sleep = sleep
    result, shown, _ = terminal("rescue", "--file", str(hex_file), typed="n\n")
    shown = _plain(shown)
    assert "hold the BOOT button" in shown and "Found: DFU mode" in shown and len(naps) >= 3
    assert world.write_calls() == []


def test_the_menu_offers_the_rescue(terminal, world, monkeypatch):
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    number = [key for key, _, _ in cli._MENU].index("rescue") + 1
    result, shown, _ = terminal(typed=f"{number}\n")
    assert "nothing needs rescuing" in _plain(shown).replace("\n", " ")
