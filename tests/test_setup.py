"""Setting up the computer: what is missing is worked out from the machine, shown, and done in one go."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from fpv_flasher import cli, ops, system
from fpv_flasher.messages import UserError


@pytest.fixture
def machine(env, monkeypatch, tmp_path):
    """A computer with nothing set up: no group membership, no rules. Records what sudo is asked to do."""
    rules = tmp_path / "70-fpv-flasher.rules"
    ran: list[list[str]] = []

    def sudo(command, stdin=None):
        ran.append(command)
        if command[0] == "tee":
            rules.write_text(stdin)
        return True

    env.run_privileged, env.authenticate = sudo, lambda: True
    monkeypatch.setattr(system, "UDEV_RULE_FILE", rules)
    monkeypatch.setattr(system, "existing_rules", lambda rule_file=None: [
        line for line in (rules.read_text().splitlines() if rules.exists() else []) if not line.startswith("#")])
    monkeypatch.setattr(system, "device_group", lambda path: "serialfolk")
    monkeypatch.setattr(system, "user_groups", lambda: ["users"])
    monkeypatch.setattr(system, "user_name", lambda: "pilot")
    monkeypatch.setattr(system, "listed_in_group", lambda group, user: ["usermod", "-aG", group, user] in ran)
    monkeypatch.setattr(system, "modemmanager_running", lambda proc=None: True)
    monkeypatch.setattr(cli, "make_env", lambda: env)
    monkeypatch.setitem(cli.state, "json", False)
    return ran


def states(report):
    return {item.key: item.state for item in report.items}


def test_what_is_missing_is_read_from_the_machine(env, machine):
    report = ops.setup_report(env)
    assert states(report) == {"tool": "ok", "serial_group": "todo", "dfu_rule": "todo", "device_rules": "todo"}
    group = next(item for item in report.items if item.key == "serial_group")
    assert group.commands == [["usermod", "-aG", "serialfolk", "pilot"]]  # the group the ports have here
    device = next(item for item in report.items if item.key == "device_rules")
    assert 'ATTRS{idVendor}=="1234"' in device.rules[0] and "ModemManager" in device.detail
    assert machine == []  # looking changes nothing


def test_one_yes_does_all_of_it(env, machine):
    after = ops.apply_setup(env, ops.setup_report(env))
    assert [command[0] for command in machine] == ["usermod", "tee", "udevadm", "udevadm"]
    assert states(after) == {"tool": "ok", "serial_group": "relogin", "dfu_rule": "ok", "device_rules": "ok"}
    assert after.relogin and not after.todo
    written = system.UDEV_RULE_FILE.read_text()
    assert system.DFU_CLASS_RULE in written and "1234" in written
    ops.apply_setup(env, after)
    assert len(machine) == 4  # nothing left to do: nothing more is run


def test_the_dfu_rule_names_no_maker_and_no_chip():
    assert "idVendor" not in system.DFU_CLASS_RULE and "idProduct" not in system.DFU_CLASS_RULE
    assert "fe01" in system.DFU_CLASS_RULE and 'TAG+="uaccess"' in system.DFU_CLASS_RULE


def test_a_missing_tool_is_installed_with_the_package_tool_this_system_has(env, machine, monkeypatch):
    env.settings.dfu_util = "no-such-dfu-util"
    monkeypatch.setattr(system.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "pacman" else None)
    tool = ops.setup_report(env).items[0]
    assert tool.state == "todo" and tool.commands == [["/usr/bin/pacman", "-S", "--noconfirm", "--needed", "dfu-util"]]
    monkeypatch.setattr(system.shutil, "which", lambda name: None)
    assert ops.setup_report(env).items[0].state == "cannot"


def test_without_a_flight_controller_the_serial_group_waits(env, machine, world):
    world.set("mode", "gone")
    report = ops.setup_report(env)
    assert states(report) == {"tool": "ok", "serial_group": "later", "dfu_rule": "todo"}


def test_a_command_that_fails_stops_the_setup_and_says_which(env, machine):
    env.run_privileged = lambda command, stdin=None: False
    with pytest.raises(UserError) as err:
        ops.apply_setup(env, ops.setup_report(env))
    assert err.value.code == "E_SETUP_FAILED" and "usermod" in err.value.rendered.why


def test_the_setup_command_shows_everything_first_and_changes_nothing_on_no(env, machine):
    result = CliRunner().invoke(cli.app, ["setup"], input="n\n")
    assert result.exit_code == 0 and machine == []
    assert "sudo usermod -aG serialfolk pilot" in result.output and "Nothing was changed." in result.output
    result = CliRunner().invoke(cli.app, ["setup"], input="y\n")
    assert result.exit_code == 0 and len(machine) == 4
    assert "This computer is set up." in result.output and "Log out and in again" in result.output
    assert "Nothing to do" not in CliRunner().invoke(cli.app, ["setup"]).output  # still: log out and in


def test_the_first_run_offers_the_setup_once(env, machine, first_run_offer, hex_file, monkeypatch):
    monkeypatch.setattr(cli, "_first_run", first_run_offer)
    result = CliRunner().invoke(cli.app, ["flash", "--file", str(hex_file), "--dry-run"], input="n\n")
    assert "First run:" in result.output and "You can do it later with: fpv-flasher setup" in result.output
    assert machine == [] and "Dry run finished" in result.output
    again = CliRunner().invoke(cli.app, ["flash", "--file", str(hex_file), "--dry-run"])
    assert "First run:" not in again.output and "Dry run finished" in again.output


def test_the_first_run_says_nothing_when_the_computer_is_ready(env, machine, first_run_offer, hex_file, monkeypatch):
    monkeypatch.setattr(cli, "_first_run", first_run_offer)
    ops.apply_setup(env, ops.setup_report(env))
    monkeypatch.setattr(system, "user_groups", lambda: ["serialfolk"])
    result = CliRunner().invoke(cli.app, ["flash", "--file", str(hex_file), "--dry-run"])
    assert "not fully set up" not in result.output and "Dry run finished" in result.output
