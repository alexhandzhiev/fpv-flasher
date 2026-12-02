"""What a graphical front end builds on: structured data, JSON, passive listing, sessions."""

from __future__ import annotations

import json
import threading

import pytest
from typer.testing import CliRunner

from fpv_flasher import api, cli, ops, serialize
from fpv_flasher.classify import Outcome
from fpv_flasher.detect import SerialPort
from fpv_flasher.flash import run_flash
from fpv_flasher.gate import PreflightError, Status
from fpv_flasher.model import CONFIRM_WORD, FlashOptions
from fpv_flasher.ui import Phase

from conftest import BOARD, FLASH_BASE, PORT_PATH, FakeUi, firmware_bytes


# --- structured data from the workflow ---------------------------------------------------
def test_a_flash_announces_its_phases_in_order(env, hex_file):
    ui = FakeUi()
    run_flash(env, FlashOptions(file=hex_file), ui)
    assert ui.phases == [Phase.CHECKS, Phase.RESTARTING_TO_DFU, Phase.WAITING_FOR_DFU, Phase.DFU_CHECKS,
                         Phase.CONFIRM, Phase.WRITING, Phase.WAITING_FOR_RESTART,
                         Phase.COMPARING_SETTINGS]


def test_readback_has_its_own_phase(env, hex_file):
    ui = FakeUi()
    run_flash(env, FlashOptions(file=hex_file, readback=True), ui)
    assert ui.phases[-4:] == [Phase.WRITING, Phase.READING_BACK, Phase.WAITING_FOR_RESTART,
                              Phase.COMPARING_SETTINGS]


def test_every_check_is_reported_as_it_finishes(env, hex_file):
    ui = FakeUi()
    result = run_flash(env, FlashOptions(file=hex_file), ui)
    assert ui.live_checks == result.checks and len(ui.live_checks) > 10


def test_the_plan_is_data_not_sentences(env, hex_file):
    ui = FakeUi()
    run_flash(env, FlashOptions(file=hex_file), ui)
    view = ui.views[0]
    assert view.board == BOARD and view.port_path == PORT_PATH and view.file == hex_file
    assert view.writes == ((FLASH_BASE, len(firmware_bytes())),) and view.start_address == FLASH_BASE
    assert view.address_source == "hex" and not view.full_erase and view.confirm_word == CONFIRM_WORD
    assert view.erase[0][0] == FLASH_BASE and view.backup_dir is not None
    assert [question.key for question in ui.questions] == ["enter_dfu", "confirm_flash"]
    assert ui.questions[1].expects == CONFIRM_WORD


def test_progress_says_which_run_it_belongs_to(env, hex_file):
    ui = FakeUi()
    run_flash(env, FlashOptions(file=hex_file), ui)
    assert {(event.stage, event.step, event.steps) for event in ui.events} == {("Erase", 1, 1), ("Download", 1, 1)}


def test_the_result_carries_states_a_program_can_test(env, hex_file):
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert {fact.key: fact.state for fact in result.facts} == {
        "transfer": "confirmed", "readback": "not_requested", "restart": "confirmed",
        "identity": "confirmed", "sensors": "not_compared", "configuration": "unchanged"}
    assert result.state("transfer") == "confirmed" and result.state("tool") is None


def test_a_failed_flash_states_how_the_transfer_ended(env, world, hex_file):
    world.set("scenario", "vanish")
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.FLASH_FAILED and result.state("transfer") == "interrupted"


# --- everything shown can be written as JSON -----------------------------------------------
def test_plan_and_result_survive_json(env, hex_file):
    ui = FakeUi()
    result = run_flash(env, FlashOptions(file=hex_file), ui)
    plan = json.loads(json.dumps(serialize.plan(ui.views[0])))
    assert plan["writes"] == [{"address": FLASH_BASE, "bytes": len(firmware_bytes())}]
    assert plan["confirm_word"] == CONFIRM_WORD and plan["commands"][0][0].endswith("dfu-util")
    assert plan["rows"][0]["label"] == "Flight controller"
    data = json.loads(json.dumps(serialize.flash_result(result)))
    assert data["outcome"] == "FLASH_SUCCESS" and data["exit_code"] == 0 and data["level"] == "good"
    assert data["identity_after"]["board"] == BOARD and len(data["checklist"]) > 5
    # the simulated flight controller runs old firmware: no sensor report, and a newer series is flashed
    assert all(check["status"] in ("PASS", "WARN", "NOT POSSIBLE") for check in data["checks"])


def test_a_refused_flash_serialises_with_the_failed_checks(env, tmp_path):
    with pytest.raises(PreflightError) as err:
        run_flash(env, FlashOptions(file=tmp_path / "missing.hex"), FakeUi())
    data = json.loads(json.dumps(serialize.error(err.value)))
    assert data["code"] == "E_PREFLIGHT" and data["level"] == "error"
    assert [detail["code"] for detail in data["details"]] == ["E_FILE_MISSING"]


def test_devices_serialise_in_both_modes(env, world):
    normal = serialize.device(ops.list_devices(env)[0])
    assert normal["mode"] == "NORMAL" and normal["identity"]["board"] == BOARD and normal["dfu_access"] is None
    world.set("mode", "dfu")
    world.usb_accessible = False
    in_dfu = json.loads(json.dumps(serialize.device(ops.list_devices(env)[0])))
    assert in_dfu["mode"] == "DFU" and in_dfu["identity"] is None and in_dfu["dfu_access"] is False


# --- passive listing: nothing is opened ----------------------------------------------------
def test_listing_ports_opens_nothing(env, world):
    env.open_transport = lambda device: pytest.fail("a passive listing must not open a port")
    ports = ops.list_ports(env)
    assert [(port.mode, port.port_path, port.device) for port in ports] == [("SERIAL", PORT_PATH, "fake-serial-0")]
    world.set("mode", "dfu")
    assert [(port.mode, port.device, port.accessible) for port in ops.list_ports(env)] == [("DFU", "", True)]
    assert world.cli_entered == 0


def test_watching_reports_plugging_unplugging_and_mode_changes(env, world):
    env.open_transport = lambda device: pytest.fail("watching must not open a port")
    steps = iter(["dfu", "gone", "normal", None])
    done = []

    def sleep(seconds):
        step = next(steps)
        if step is None:
            done.append(1)
        else:
            world.set("mode", step)

    env.sleep = sleep
    changes = list(ops.watch_ports(env, lambda: bool(done)))
    seen = [([p.mode for p in change.added], [p.mode for p in change.removed]) for change in changes]
    assert seen == [(["SERIAL"], []), (["DFU"], ["SERIAL"]), ([], ["DFU"]), (["SERIAL"], [])]
    assert changes[2].ports == () and len(changes[3].ports) == 1


def test_watching_can_skip_what_is_already_connected(env, world):
    stops = iter([False, False, True])
    assert list(ops.watch_ports(env, lambda: next(stops), initial=False)) == []


def test_a_serial_device_without_a_usb_port_is_still_listed(env):
    env.list_usb = lambda: []
    env.list_serial = lambda: [SerialPort("ttyX", None, "1a2b", None, "", "", False)]
    (port,) = ops.list_ports(env)
    assert (port.port_path, port.usb_id, port.label, port.accessible) == ("ttyX", "1a2b:?", "ttyX", False)


# --- sessions --------------------------------------------------------------------------
def test_a_session_flashes_in_the_background_and_reports_when_done(env, world, hex_file):
    finished = threading.Event()
    session = api.FlashSession(env, FlashOptions(file=hex_file), FakeUi(), on_done=lambda s: finished.set())
    session.start()
    assert finished.wait(60) and session.wait(10) and not session.running
    assert session.error is None and session.result.outcome is Outcome.FLASH_SUCCESS
    assert world.flashed() == {FLASH_BASE: firmware_bytes()}


def test_a_session_keeps_a_refusal_as_its_error(env, tmp_path, world):
    session = api.FlashSession(env, FlashOptions(file=tmp_path / "missing.hex"), FakeUi())
    session.start()
    assert session.wait(60)
    assert session.result is None and session.error.code == "E_PREFLIGHT"
    assert world.write_calls() == []


def test_a_session_stop_before_the_write_changes_nothing(env, world, hex_file):
    class StopAtPrompt(FakeUi):
        def ask_text(self, question):
            session.stop()
            return super().ask_text(question)

    session = api.FlashSession(env, FlashOptions(file=hex_file), StopAtPrompt())
    session.start()
    assert session.wait(60)
    assert session.result.outcome is Outcome.CANCELLED and world.write_calls() == []


def test_a_front_end_that_breaks_before_the_write_ends_the_session_with_an_error(env, world, hex_file):
    class Broken(FakeUi):
        def plan(self, view):
            raise RuntimeError("window closed")

    called = []

    def on_done(session):
        called.append(session)
        raise RuntimeError("and its callback breaks too")

    session = api.FlashSession(env, FlashOptions(file=hex_file), Broken(), on_done)
    session.start()
    assert session.wait(60) and called == [session]
    assert session.error.code == "E_INTERNAL" and "window closed" in session.error.rendered.why
    assert world.write_calls() == []


def test_a_session_runs_once(env, hex_file):
    session = api.FlashSession(env, FlashOptions(file=hex_file, dry_run=True), FakeUi())
    assert session.run().outcome is Outcome.DRY_RUN_PASSED
    with pytest.raises(RuntimeError):
        session.start()


# --- the command line in --json mode -----------------------------------------------------
@pytest.fixture
def run_json(env, monkeypatch):
    """Run a command with --json; returns (exit code, the events printed)."""
    monkeypatch.setattr(cli, "make_env", lambda: env)
    monkeypatch.setitem(cli.state, "json", False)  # put back when the test ends

    def invoke(*args, typed=""):
        result = CliRunner().invoke(cli.app, ["--json", *args], input=typed)
        return result.exit_code, [json.loads(line) for line in result.output.splitlines()]

    return invoke


def test_json_flash_is_a_stream_of_events_ending_in_the_result(run_json, hex_file, world):
    code, events = run_json("flash", "--file", str(hex_file), typed="yes\nFLASH\n")
    kinds = [event["event"] for event in events]
    assert code == 0 and kinds[-1] == "result" and kinds.count("result") == 1
    assert [e["phase"] for e in events if e["event"] == "phase"] == [
        "checks", "restarting_to_dfu", "waiting_for_dfu", "dfu_checks", "confirm", "writing", "waiting_for_restart",
        "comparing_settings"]
    questions = [e for e in events if e["event"] == "question"]
    assert [(q["key"], q["kind"]) for q in questions] == [("enter_dfu", "confirm"), ("confirm_flash", "text")]
    assert kinds.index("plan") < kinds.index("question", kinds.index("plan")) < kinds.index("progress")
    assert {"event": "progress", "stage": "Download", "percent": 100, "step": 1, "steps": 1,
            "label": "Download"} in events
    final = events[-1]
    assert final["command"] == "flash" and final["schema"] == serialize.SCHEMA
    assert final["outcome"] == "FLASH_SUCCESS" and final["identity_after"]["version"] == "2026.6.2"
    assert world.flashed() == {FLASH_BASE: firmware_bytes()}


@pytest.mark.parametrize("typed", ["yes\nflash\n", "yes\n", "yes\nyes\n", "\nFLASH\n", ""])
def test_json_flash_without_the_exact_confirmation_writes_nothing(run_json, hex_file, world, typed):
    code, events = run_json("flash", "--file", str(hex_file), typed=typed)
    assert code == 1 and events[-1]["outcome"] == "CANCELLED" and events[-1]["checklist"] == []
    assert world.write_calls() == []


def test_json_flash_refused_ends_in_an_error_event(run_json, tmp_path, world):
    code, events = run_json("flash", "--file", str(tmp_path / "missing.hex"))
    assert code == 1 and events[-1]["event"] == "error" and events[-1]["code"] == "E_PREFLIGHT"
    assert events[-1]["details"][0]["code"] == "E_FILE_MISSING"
    failed = [e for e in events if e["event"] == "check" and e["status"] == Status.FAIL.value]
    assert len(failed) == 1 and failed[0]["message"]["code"] == "E_FILE_MISSING"


def test_json_exit_code_follows_the_outcome(run_json, hex_file, world):
    world.set("next_version", world.get("version"))
    world.set("next_revision", world.get("revision"))
    code, events = run_json("flash", "--file", str(hex_file), typed="yes\nFLASH\n")
    assert events[-1]["outcome"] in ("WRITTEN_IDENTITY_UNVERIFIED", "RESULT_UNCERTAIN")
    assert code == events[-1]["exit_code"] != 0


def test_json_detect_verify_history(run_json, hex_file, world):
    code, events = run_json("detect")
    assert code == 0 and len(events) == 1 and events[0]["devices"][0]["identity"]["board"] == BOARD
    code, events = run_json("detect", "--passive")
    assert code == 0 and events[0]["ports"][0]["mode"] == "SERIAL"
    assert run_json("history")[1][0]["flashes"] == []
    run_json("flash", "--file", str(hex_file), typed="yes\nFLASH\n")
    code, events = run_json("history")
    assert [flash["status"] for flash in events[0]["flashes"]] == ["FLASH_SUCCESS"]
    code, events = run_json("verify")
    assert code == 0 and events[0]["ok"] is True and events[0]["version_ok"] is True


def test_json_with_nothing_connected(run_json, world):
    world.set("mode", "gone")
    assert run_json("detect") == (0, [{"event": "result", "schema": serialize.SCHEMA, "command": "detect",
                                       "devices": []}])
    code, events = run_json("verify")
    assert code == 1 and events == [dict(events[0], event="error", code="E_NO_DEVICE")]


def test_json_backup_and_permissions(run_json, world, monkeypatch):
    code, events = run_json("backup")
    assert code == 0 and "diff_all.txt" in [f["name"] for f in events[0]["files"]]
    code, events = run_json("permissions")
    assert code == 0 and events[0]["devices"][0]["kind"] == "flight controller" and events[0]["installed"] is False


def test_json_permissions_install_asks_first(run_json, env, world, monkeypatch):
    ran = []
    env.run_privileged = lambda command, stdin=None: ran.append(command) or True
    code, events = run_json("permissions", "--install", typed="no\n")
    assert events[0]["event"] == "question" and events[0]["key"] == "install_rules"
    assert events[-1]["installed"] is False and ran == []
    code, events = run_json("permissions", "--install", typed="yes\n")
    assert events[-1]["installed"] is True and ran


def test_json_unexpected_problem_is_an_error_event_with_exit_two(run_json, monkeypatch):
    monkeypatch.setattr(ops, "list_devices", lambda env: 1 / 0)
    code, events = run_json("detect")
    assert code == 2 and events[-1]["event"] == "error" and events[-1]["code"] == "E_INTERNAL"


def test_json_diagnose_also_saves_to_a_file(run_json, tmp_path):
    code, events = run_json("diagnose", "--output", str(tmp_path / "report.json"))
    assert code == 0 and "fpv-flasher" in events[0]["system"]
    assert json.loads((tmp_path / "report.json").read_text())["devices"][0]["mode"] == "NORMAL"


# --- passive commands for people ---------------------------------------------------------
def test_detect_passive_and_watch_for_people(env, world, monkeypatch):
    import io

    from rich.console import Console

    monkeypatch.setattr(cli, "make_env", lambda: env)
    env.open_transport = lambda device: pytest.fail("must not open a port")
    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, width=200, highlight=False))
    assert CliRunner().invoke(cli.app, ["detect", "--passive"]).exit_code == 0
    assert "fake-serial-0" in out.getvalue() and "Nothing was opened" in out.getvalue()

    steps = iter(["dfu", "gone"])

    def sleep(seconds):
        step = next(steps, None)
        if step is None:
            raise KeyboardInterrupt
        world.set("mode", step)

    env.sleep = sleep
    out.seek(0)
    out.truncate()
    assert CliRunner().invoke(cli.app, ["watch"]).exit_code == 0
    lines = out.getvalue().splitlines()
    assert [line[:8] for line in lines] == ["+ SERIAL", "- SERIAL", "+ DFU   ", "- DFU   ", "Nothing "]


def test_json_watch_emits_one_event_per_change(run_json, env, world):
    steps = iter(["dfu"])

    def sleep(seconds):
        step = next(steps, None)
        if step is None:
            raise KeyboardInterrupt
        world.set("mode", step)

    env.sleep = sleep
    code, events = run_json("watch")
    assert code == 0 and [event["event"] for event in events] == ["ports", "ports"]
    assert events[1]["added"][0]["mode"] == "DFU" and events[1]["removed"][0]["mode"] == "SERIAL"


# --- live indicators on a real terminal ------------------------------------------------------
def test_a_flash_on_a_terminal_shows_a_spinner_for_every_wait(terminal, hex_file, world):
    result, shown, started = terminal("flash", "--file", str(hex_file), "--readback", typed="y\nFLASH\n")
    assert result.exit_code == 0 and result.exception is None
    assert [text.split("…")[0] for text in started] == [
        "Checking", "Restarting the flight controller into DFU mode",
        "Waiting for the flight controller to appear in DFU mode", "Checking the device in DFU mode",
        "Starting the write", "Reading the firmware back", "Waiting for the flight controller to restart",
        "Comparing the settings with the backup"]
    assert "Download" in shown and "Erase" in shown and "FLASH_SUCCESS" in shown
    assert world.flashed() == {FLASH_BASE: firmware_bytes()}


def test_spinners_stop_when_a_command_fails_or_finishes(terminal, world, tmp_path):
    for args in (["detect"], ["backup"], ["verify"], ["permissions"], ["diagnose"]):
        result, shown, started = terminal(*args)
        assert result.exit_code == 0 and result.exception is None, args
    assert len(started) == 5
    world.set("mode", "gone")
    for args in (["detect"], ["backup"], ["flash", "--file", str(tmp_path / "missing.hex")]):
        result, shown, started = terminal(*args)
        assert result.exit_code == 1 and "E_" in shown, args


def test_the_spinner_names_the_check_that_is_running(env, hex_file):
    ui = FakeUi()
    run_flash(env, FlashOptions(file=hex_file, dry_run=True), ui)
    assert ("A", "Firmware file valid and prepared") in ui.started
    assert ("A", "Exactly one device selected") in ui.started


def test_json_mode_never_starts_a_spinner(run_json, monkeypatch):
    code, events = run_json("detect")
    assert code == 0 and len(events) == 1 and cli.busy._live is None


# --- the "before you start" card -------------------------------------------------------------
def test_a_flash_begins_with_the_briefing(env, hex_file):
    from fpv_flasher.model import briefing

    ui = FakeUi()
    run_flash(env, FlashOptions(file=hex_file, dry_run=True), ui)
    keys = [item.key for item in ui.briefings[0]]
    assert keys == ["props", "exclusive", "cable", "firmware", "settings", "dry_run", "recovery"]
    assert [item.key for item in briefing(FlashOptions(file=hex_file, full_erase=True, sudo=True))
            if item.level == "warning"] == ["full_erase", "sudo"]
    assert "settings" not in [item.key for item in briefing(FlashOptions(file=hex_file, full_erase=True))]


def test_the_briefing_is_shown_before_the_checks_and_with_no_command(terminal, hex_file):
    result, shown, _ = terminal("flash", "--file", str(hex_file), "--dry-run")
    assert result.exit_code == 0
    assert shown.index("Before you start") < shown.index("Propellers off") < shown.index("Preflight checks")
    assert "hold BOOT" in shown
    result, shown, _ = terminal()
    assert "Before you start" in shown and "Propellers off" in shown


def test_json_flash_starts_with_the_briefing_event(run_json, hex_file):
    code, events = run_json("flash", "--file", str(hex_file), "--dry-run")
    assert events[0]["event"] == "briefing" and events[0]["items"][0] == {
        "key": "props", "title": "Propellers off", "level": "info",
        "text": "Motors can spin while you check the flight controller afterwards."}
