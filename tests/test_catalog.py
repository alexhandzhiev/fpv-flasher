"""Listing and downloading firmware from a build service, against a simulated service."""

from __future__ import annotations

import hashlib
import json

import pytest
from typer.testing import CliRunner

from fpv_flasher import catalog, cli, ops, serialize, suit
from fpv_flasher.classify import Outcome
from fpv_flasher.flash import run_flash
from fpv_flasher.model import FlashOptions
from fpv_flasher.devices import identify_port
from fpv_flasher.families import BETAFLIGHT, INAV
from fpv_flasher.messages import UserError

from conftest import BOARD, FAKE_TTY, FLASH_BASE, FakeUi, firmware_bytes, make_hex

BASE = BETAFLIGHT.build_service
KEY = "0123456789abcdef0123456789abcdef"
NEW_KEY = "fedcba9876543210fedcba9876543210"
DEVICE_OPTIONS = ["CLOUD_BUILD", "USE_DSHOT", "USE_SERIALRX_TEST"]


class Service:
    """Answers like the build service. `statuses` are handed out one per status request."""

    def __init__(self) -> None:
        self.hex = make_hex(FLASH_BASE, firmware_bytes()).encode()
        self.statuses = ["queued", "success"]
        self.hash: str | None = "sha256_" + hashlib.sha256(self.hex).hexdigest()
        self.known_keys = {KEY}
        self.file = f"betaflight_2026.6.2_STM32G474_{BOARD}_fedcba98.hex"
        self.requests: list[tuple[str, object]] = []
        self.down = False
        self.targets = [{"target": BOARD, "manufacturer": "TEST", "mcu": "STM32G47X"},
                        {"target": "OTHERBOARD", "manufacturer": "TEST", "mcu": "STM32G47X"}]
        # features that can be chosen, per release; "*" is every release not named
        self.features = {"*": ["USE_SERIALRX_TEST", "USE_DSHOT", "USE_SERIALRX_CRSF"]}
        self.releases = [
            {"release": "2026.12.0", "type": "Unstable", "date": "16-Nov-2026 00:00", "withdrawn": False},
            {"release": "2026.6.1", "type": "Stable", "date": "02-Aug-2026 00:00", "withdrawn": False},
            {"release": "2026.6.2", "type": "Stable", "date": "16-Sep-2026 00:00", "withdrawn": False},
            {"release": "2026.6.3", "type": "Stable", "date": "01-Oct-2026 00:00", "withdrawn": True},
        ]

    def __call__(self, url: str, body: bytes | None, timeout: float) -> tuple[int, bytes]:
        if self.down:
            raise UserError("E_NETWORK", host="build.betaflight.com", detail="no route")
        assert url.startswith(BASE + "/")
        path = url[len(BASE):]
        self.requests.append((path, json.loads(body) if body else None))
        if path == "/api/targets":
            return 200, json.dumps(self.targets).encode()
        if path == f"/api/targets/{BOARD}":
            return 200, json.dumps({"target": BOARD, "releases": self.releases}).encode()
        if path.startswith("/api/targets/"):
            return 404, b""
        if path.startswith("/api/options/"):
            names = self.features.get(path.rsplit("/", 1)[1], self.features["*"])
            return 200, json.dumps({"radioProtocols": [{"value": "USE_SERIALRX_CRSF", "default": True},
                                                       {"value": "USE_SERIALRX_SBUS", "default": False}],
                                    "motorProtocols": [{"value": "USE_DSHOT", "default": True}],
                                    "generalOptions": [{"value": name, "default": False} for name in names],
                                    }).encode()
        if path == "/api/builds":
            return 200, json.dumps({"key": NEW_KEY, "file": self.file, "url": f"/api/builds/{NEW_KEY}/hex"}).encode()
        if path == f"/api/builds/{NEW_KEY}/status":
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            return 200, json.dumps({"status": status, **({"hash": self.hash} if self.hash else {})}).encode()
        if path == f"/api/builds/{NEW_KEY}/hex":
            return 200, self.hex
        if path.endswith("/json"):
            key = path.split("/")[3]
            if key not in self.known_keys:
                return 404, b""
            return 200, json.dumps({"request": {"options": DEVICE_OPTIONS}}).encode()
        return 500, b"unexpected"

    def posted(self) -> dict:
        return next(body for path, body in self.requests if path == "/api/builds")


@pytest.fixture
def service(env) -> Service:
    env.http = Service()
    return env.http


@pytest.fixture
def modern(world):
    """A flight controller that says what it was built with."""
    world.build_options = (4097, 8231)
    world.build_key = KEY
    world.set("version", "26.6.1")
    return world


def none(candidates):
    return None


# --- what the flight controller reports ------------------------------------------
def test_identity_carries_build_options_and_key(env, modern):
    ident = identify_port(env, FAKE_TTY)
    assert ident.build_options == (4097, 8231) and ident.build_key == KEY
    assert serialize.identity(ident)["build_key"] == KEY


def test_older_firmware_reports_no_build(env, world):
    ident = identify_port(env, FAKE_TTY)
    assert ident.build_options == () and ident.build_key == ""


def test_a_build_key_that_is_not_one_is_ignored(env, modern):
    modern.build_key = "../../etc/passwd"
    assert identify_port(env, FAKE_TTY).build_key == ""


# --- listing ---------------------------------------------------------------------
def test_offer_lists_releases_newest_first_with_the_devices_features(env, modern, service):
    offer = ops.firmware_offer(env, None, none)
    assert [r.name for r in offer.releases] == ["2026.12.0", "2026.6.3", "2026.6.2", "2026.6.1"]
    assert (offer.board, offer.installed, offer.family) == (BOARD, "2026.6.1", "Betaflight")
    assert offer.options == tuple(DEVICE_OPTIONS) and offer.options_source == catalog.FROM_DEVICE
    assert json.dumps(serialize.firmware_offer(offer))


def test_offer_falls_back_to_the_services_defaults(env, world, service):
    offer = ops.firmware_offer(env, None, none)
    assert offer.options == ("CLOUD_BUILD", "USE_SERIALRX_CRSF", "USE_DSHOT")
    assert offer.options_source == catalog.FROM_DEFAULTS
    assert ops.options_warning(offer.options_source, False).code == "W_DEFAULT_OPTIONS"
    assert ops.options_warning(catalog.FROM_DEVICE, False) is None


def test_a_build_the_service_forgot_falls_back_to_defaults(env, modern, service):
    service.known_keys.clear()
    assert ops.firmware_offer(env, None, none).options_source == catalog.FROM_DEFAULTS


def test_a_named_board_opens_no_device(env, world, service):
    world.set("mode", "gone")
    offer = ops.firmware_offer(env, None, none, board=BOARD)
    assert offer.board == BOARD and offer.installed == "" and world.cli_entered == 0


def test_board_unknown_to_the_service(env, world, service):
    with pytest.raises(UserError) as caught:
        ops.firmware_offer(env, None, none, board="NOSUCHBOARD")
    assert caught.value.code == "E_BOARD_NOT_LISTED"


def test_dfu_mode_cannot_say_which_board(env, world, service):
    world.set("mode", "dfu")
    with pytest.raises(UserError) as caught:
        ops.firmware_offer(env, None, none)
    assert caught.value.code == "E_BOARD_NEEDED"


def test_firmware_without_a_build_service(env, world, service):
    world.variant = INAV.variant.encode()
    with pytest.raises(UserError) as caught:
        ops.firmware_offer(env, None, none)
    assert caught.value.code == "E_NO_FIRMWARE_SOURCE"


def test_no_connection_is_explained(env, modern, service):
    service.down = True
    with pytest.raises(UserError) as caught:
        ops.firmware_offer(env, None, none)
    assert caught.value.code == "E_NETWORK"


# --- choosing a release ----------------------------------------------------------
def test_latest_is_the_newest_stable_release_not_withdrawn(env, service):
    found = catalog.releases(env, BETAFLIGHT, BOARD)
    assert catalog.pick(found, "latest", BOARD).name == "2026.6.2"
    assert catalog.pick(found, "2026.12.0", BOARD).name == "2026.12.0"  # unstable only when named


@pytest.mark.parametrize("wanted, code", [("2026.6.3", "E_RELEASE_WITHDRAWN"), ("9.9.9", "E_RELEASE_UNKNOWN")])
def test_releases_that_cannot_be_had(env, service, wanted, code):
    with pytest.raises(UserError) as caught:
        catalog.pick(catalog.releases(env, BETAFLIGHT, BOARD), wanted, BOARD)
    assert caught.value.code == code


# --- downloading -----------------------------------------------------------------
def test_download_asks_for_the_devices_features_and_saves_a_checked_file(env, modern, service):
    said = []
    got = ops.download_firmware(env, None, none, on_status=said.append)
    assert service.posted() == {"target": BOARD, "release": "2026.6.2", "options": DEVICE_OPTIONS}
    assert got.path.read_bytes() == service.hex and got.path.parent == env.settings.firmware_dir
    assert got.path.name == service.file and got.verified and not got.reused
    assert got.sha256 == hashlib.sha256(service.hex).hexdigest() and got.port_path
    assert any("building" in text for text in said) and any("Downloading" in text for text in said)
    assert modern.cli_entered == 0  # the flight controller was only asked what it is
    assert json.dumps(serialize.download(got))


def test_download_again_reuses_the_file(env, modern, service):
    ops.download_firmware(env, None, none)
    assert ops.download_firmware(env, None, none).reused


def test_features_named_by_the_user_win(env, modern, service):
    got = ops.download_firmware(env, None, none, options=("CLOUD_BUILD", "USE_SERIALRX_SBUS"))
    assert service.posted()["options"] == ["CLOUD_BUILD", "USE_SERIALRX_SBUS"]
    assert got.options_source == catalog.FROM_USER


def test_a_damaged_download_is_refused_and_not_kept(env, modern, service):
    service.hash = "sha256_" + "0" * 64
    with pytest.raises(UserError) as caught:
        ops.download_firmware(env, None, none)
    assert caught.value.code == "E_DOWNLOAD_CORRUPT"
    assert not list(env.settings.firmware_dir.glob("*"))


def test_no_published_checksum_is_said_not_assumed(env, modern, service):
    service.hash = None
    assert not ops.download_firmware(env, None, none).verified


def test_a_failed_build_is_explained(env, modern, service):
    service.statuses = ["failed"]
    with pytest.raises(UserError) as caught:
        ops.download_firmware(env, None, none)
    assert caught.value.code == "E_BUILD_FAILED" and NEW_KEY in caught.value.rendered.fix


def test_a_build_that_never_finishes_times_out(env, modern, service):
    service.statuses = ["queued"]
    env.settings.build_timeout = 0.05
    with pytest.raises(UserError) as caught:
        ops.download_firmware(env, None, none)
    assert caught.value.code == "E_BUILD_TIMEOUT"


@pytest.mark.parametrize("name", ["../../evil.hex", "/etc/passwd", "a b.hex", "x.sh", ""])
def test_the_services_file_name_cannot_leave_the_folder(env, modern, service, name):
    service.file = name
    got = ops.download_firmware(env, None, none)
    assert got.path.parent == env.settings.firmware_dir and got.path.suffix == ".hex"


def test_a_download_address_elsewhere_is_refused(env, modern, service):
    original = service.__call__

    def elsewhere(url, body, timeout):
        status, data = original(url, body, timeout)
        if url.endswith("/api/builds"):
            data = json.dumps({**json.loads(data), "url": "//evil.example/fw.hex"}).encode()
        return status, data

    env.http = elsewhere
    with pytest.raises(UserError) as caught:
        ops.download_firmware(env, None, none)
    assert caught.value.code == "E_SERVICE"


def test_only_https_is_used():
    from fpv_flasher import net

    with pytest.raises(UserError) as caught:
        net.request("http://example.invalid/x")
    assert caught.value.code == "E_NETWORK"


# --- the command line ------------------------------------------------------------
@pytest.fixture
def run(env, monkeypatch):
    monkeypatch.setattr(cli, "make_env", lambda: env)
    monkeypatch.setitem(cli.state, "json", False)
    runner = CliRunner()
    return lambda *args: runner.invoke(cli.app, list(args))


def test_firmware_list_command(run, modern, service):
    result = run("firmware", "list")
    assert result.exit_code == 0, result.output
    assert "installed now" in result.output and "latest stable" in result.output and "withdrawn" in result.output
    assert "USE_SERIALRX_TEST" in result.output


def test_firmware_list_warns_about_standard_features(run, world, service):
    result = run("firmware", "list")
    assert result.exit_code == 0 and "standard set" in result.output


def test_firmware_download_command_json(run, modern, service):
    result = run("--json", "firmware", "download", "--release", "2026.6.1")
    last = json.loads(result.output.strip().splitlines()[-1])
    assert result.exit_code == 0 and last["event"] == "result" and last["command"] == "firmware download"
    assert last["release"] == "2026.6.1" and last["verified"] and last["options_source"] == "device"


def test_flash_with_a_release_downloads_then_checks(run, modern, service):
    result = run("flash", "--release", "latest", "--dry-run")
    assert result.exit_code == 0, result.output
    assert "Firmware ready" in result.output and "Dry run finished" in result.output
    assert not modern.write_calls()


@pytest.mark.parametrize("args", [("flash",), ("flash", "--file", "x.hex", "--release", "latest"),
                                  ("flash", "--file", "x.hex", "--option", "USE_X")])
def test_flash_needs_exactly_one_source(run, world, service, args):
    result = run(*args)
    assert result.exit_code == 1 and "Say which firmware to flash" in result.output
    assert not service.requests and world.cli_entered == 0


# --- is it the right firmware for this board? ------------------------------------
def codes(notes) -> list[str]:
    return [note.code for note in notes]


def test_a_plain_same_version_download_raises_nothing(env, modern, service):
    modern.set("version", "26.6.2")
    got = ops.download_firmware(env, None, none)
    assert got.notes == () and "checksum matches" in got.source


def test_other_versions_of_the_board_are_pointed_out(env, modern, service):
    service.targets += [{"target": BOARD.replace("_V2", "_V3"), "manufacturer": "TEST", "mcu": "STM32G47X"},
                        {"target": BOARD.replace("_V2", ""), "manufacturer": "TEST", "mcu": "STM32G47X"},
                        {"target": BOARD + "_X", "manufacturer": "ELSE", "mcu": "STM32G47X"}]
    offer = ops.firmware_offer(env, None, none)
    note = next(n for n in offer.notes if n.code == "I_BOARD_VARIANTS")
    assert "TESTBOARD_V3" in note.what and "TESTBOARD," in note.what
    assert "OTHERBOARD" not in note.what and "_X" not in note.what  # another maker's board is not a version of this one
    assert note.level == "info"


@pytest.mark.parametrize("field, value, word", [("manufacturer", "ELSE", "manufacturer"), ("mcu", "STM32F405", "processor")])
def test_a_board_of_the_same_name_that_is_not_this_board(env, modern, service, field, value, word):
    service.targets[0][field] = value
    note = next(n for n in ops.firmware_offer(env, None, none).notes if n.code == "W_TARGET_DIFFERS")
    assert word in note.why.lower() and value in note.why


def test_older_bigger_and_unstable_choices_are_flagged(env, modern, service):
    modern.set("version", "26.6.2")
    assert codes(ops.download_firmware(env, None, none, "2026.6.1").notes) == ["W_DOWNGRADE"]
    assert codes(ops.download_firmware(env, None, none, "2026.12.0").notes) == ["W_UNSTABLE_RELEASE", "W_BIG_UPDATE"]


@pytest.mark.parametrize("old, new, change", [
    ("2026.6.2", "2026.6.2", suit.SAME), ("2026.6.1", "2026.6.2", suit.NEWER), ("4.5.5", "2025.12.1", suit.BIG_STEP),
    ("2025.12.5", "2026.6.0", suit.BIG_STEP), ("2026.6.2", "4.5.5", suit.OLDER), ("2026.6.2", "2026.6.2-RC1", suit.SAME),
    ("", "2026.6.2", suit.UNKNOWN), ("2026.6.2", "nightly", suit.UNKNOWN)])
def test_version_direction(old, new, change):
    assert suit.version_change(old, new) == change


def test_a_feature_the_new_release_dropped_is_named(env, modern, service):
    service.features["2026.6.2"] = ["USE_DSHOT", "USE_SERIALRX_CRSF"]  # USE_SERIALRX_TEST is gone
    note = next(n for n in ops.download_firmware(env, None, none).notes if n.code == "W_FEATURE_MISSING")
    assert "USE_SERIALRX_TEST" in note.what and "CLOUD_BUILD" not in note.what


def test_the_sensors_are_read(env, modern):
    assert identify_port(env, FAKE_TTY).detected_sensors == ("gyro", "accelerometer")
    modern.sensors = bytes([0, 1, 1, 255])
    assert identify_port(env, FAKE_TTY).detected_sensors == ()


def checks_by_name(result) -> dict:
    return {check.name: check for check in result.checks}


def test_preflight_shows_sensors_version_and_the_downloads_notes(env, modern, service, hex_file):
    got = ops.download_firmware(env, None, none, "2026.12.0")
    result = run_flash(env, FlashOptions(file=got.path, dry_run=True, source=got.source, notices=got.notes), FakeUi())
    checks = checks_by_name(result)
    assert checks["Sensors detected by the firmware running now"].status.value == "PASS"
    assert "gyro" in checks["Sensors detected by the firmware running now"].detail
    assert checks["Version change"].status.value == "PASS"  # the simulated file is named 2026.6.2
    flagged = [c.message.code for c in result.checks if c.name == "Downloaded firmware suits this board" and c.message]
    assert flagged == ["W_UNSTABLE_RELEASE", "W_BIG_UPDATE"]
    assert result.outcome is Outcome.DRY_RUN_PASSED  # they warn; they do not block


def test_preflight_warns_when_no_gyro_is_detected_now(env, modern, hex_file):
    modern.sensors = bytes([0, 1, 1, 255])
    check = checks_by_name(run_flash(env, FlashOptions(file=hex_file, dry_run=True), FakeUi()))[
        "Sensors detected by the firmware running now"]
    assert check.status.value == "WARN" and check.message.code == "W_NO_GYRO_NOW"


def test_older_firmware_that_reports_no_sensors(env, world, hex_file):
    result = run_flash(env, FlashOptions(file=hex_file, dry_run=True), FakeUi())
    assert checks_by_name(result)["Sensors detected by the firmware running now"].status.value == "NOT POSSIBLE"


def test_a_flash_that_loses_the_gyro_is_not_a_success(env, modern, hex_file):
    modern.next_sensors = bytes([0, 14, 1, 255])
    ui = FakeUi()
    result = run_flash(env, FlashOptions(file=hex_file), ui)
    assert result.outcome is Outcome.WRITTEN_SENSOR_MISSING and result.outcome.exit_code == 3
    assert result.state("sensors") == "lost" and result.outcome.needs_checklist
    lost = next(m for m in result.messages if m.code == "W_SENSOR_LOST")
    assert "gyro" in lost.what and BOARD in lost.fix
    assert any("Version change" == c.name for c in result.checks)


def test_a_flash_that_keeps_its_sensors_says_so(env, modern, hex_file):
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.FLASH_SUCCESS and result.state("sensors") == "detected"


def test_sensors_not_compared_when_the_old_firmware_did_not_report_them(env, world, hex_file):
    result = run_flash(env, FlashOptions(file=hex_file), FakeUi())
    assert result.outcome is Outcome.FLASH_SUCCESS and result.state("sensors") == "not_compared"
