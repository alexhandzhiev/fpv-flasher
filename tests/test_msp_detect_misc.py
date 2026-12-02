import re
from pathlib import Path

import pytest

from fpv_flasher import backup, detect, messages, msp, profiles, system
from fpv_flasher.messages import UserError
from fpv_flasher.ui import Question

from conftest import BOARD, FakeFc

SRC = Path(__file__).parent.parent / "src" / "fpv_flasher"


# --- MSP ---------------------------------------------------------------------
def test_request_frame():
    assert msp.encode_request(1) == b"$M<\x00\x01\x01"


def test_decode_skips_noise_and_bad_checksum():
    good = b"$M>\x02\x03\x19\x0c" + bytes([2 ^ 3 ^ 0x19 ^ 0x0C])
    assert msp.decode_frame(b"junk" + good) == (3, b"\x19\x0c", False)
    assert msp.decode_frame(good[:-1] + b"\x00") is None
    assert msp.decode_frame(good[:5]) is None


def test_identify(world):
    ident = msp.MspClient(FakeFc(world), 0.3, "port").identify()
    assert ident.variant == "BTFL" and ident.is_betaflight
    assert ident.version == "2025.12.2"
    assert ident.board == BOARD and ident.target_name == "STM32G47X"
    assert ident.manufacturer == "TEST" and ident.api == "1.47"
    assert ident.git_revision == "abc1234"


def test_version_formats():
    assert msp.format_version("BTFL", 4, 5, 1) == "4.5.1"
    assert msp.format_version("BTFL", 26, 6, 2) == "2026.6.2"
    assert msp.format_version("INAV", 8, 0, 1) == "8.0.1"


def test_silent_device_is_explained(world):
    world.set("mode", "dfu")  # the fake FC stops answering
    with pytest.raises(UserError) as err:
        msp.MspClient(FakeFc(world), 0.1, "port-x").identify()
    assert err.value.code == "E_NO_MSP" and "port-x" in err.value.rendered.what


def test_cli_session_and_backup(world, tmp_path):
    fc = FakeFc(world)
    session = msp.CliSession(fc, 2.0, idle=0.02)
    session.enter()
    outputs = backup.collect(session, with_dump=True)
    assert outputs["version.txt"].startswith("# Betaflight")
    assert "set gyro_lpf1_static_hz = 0" in outputs["diff_all.txt"]
    assert "# master" in outputs["diff_all.txt"]  # comment lines are not mistaken for the prompt
    ident = msp.FcIdentity(board_name=BOARD, variant="BTFL", version="2025.12.2")
    first = backup.save(tmp_path / "b", outputs, ident, "9-1", "S")
    second = backup.save(tmp_path / "b", outputs, ident, "9-1", "S")
    assert first.directory != second.directory  # never overwritten
    assert (first.directory / "metadata.json").is_file()
    assert set(first.files) == {"version.txt", "diff_all.txt", "dump.txt"}


def test_empty_backup_is_refused():
    class Empty:
        def command(self, text):
            return "\n"

    with pytest.raises(UserError) as err:
        backup.collect(Empty(), False)
    assert err.value.code == "E_BACKUP_FAILED"


# --- USB detection from sysfs --------------------------------------------------
def _usb(root: Path, name: str, vid: str, pid: str, interfaces: list[tuple[str, str, str]]):
    dev = root / name
    dev.mkdir(parents=True)
    for key, value in {"idVendor": vid, "idProduct": pid, "serial": "SER" + name, "product": "P",
                       "busnum": "9", "devnum": "4", "uevent": "DEVNAME=bus/usb/009/004\n"}.items():
        (dev / key).write_text(value + "\n")
    for index, (cls, sub, proto) in enumerate(interfaces):
        iface = dev / f"{name}:1.{index}"
        iface.mkdir()
        (iface / "bInterfaceClass").write_text(cls)
        (iface / "bInterfaceSubClass").write_text(sub)
        (iface / "bInterfaceProtocol").write_text(proto)


def test_dfu_devices_found_by_interface_class_not_by_id(tmp_path):
    root = tmp_path / "sys"
    _usb(root, "9-1", "aaaa", "bbbb", [("fe", "01", "02")])      # unknown IDs, DFU mode
    _usb(root, "9-2", "cccc", "dddd", [("02", "02", "01"), ("0a", "00", "00")])  # serial device
    _usb(root, "9-3.1", "eeee", "ffff", [("fe", "01", "01")])    # DFU runtime, not DFU mode
    (root / "usb9").mkdir()
    devices = {d.port_path: d for d in detect.list_usb_devices(root, tmp_path / "dev")}
    assert set(devices) == {"9-1", "9-2", "9-3.1"}
    assert devices["9-1"].is_dfu and not devices["9-2"].is_dfu and not devices["9-3.1"].is_dfu
    assert devices["9-1"].usb_id == "aaaa:bbbb"
    assert devices["9-1"].devnode == tmp_path / "dev" / "bus/usb/009/004"
    assert not detect.can_open_usb(devices["9-1"])


# --- messages --------------------------------------------------------------
@pytest.mark.parametrize("code", sorted(messages.CATALOG))
def test_every_message_has_three_plain_parts(code):
    rendered = messages.render(code)
    for part in (rendered.what, rendered.why, rendered.fix):
        assert "{" not in part and "}" not in part
        assert "Traceback" not in part
    assert rendered.what and rendered.fix
    assert messages.CATALOG[code].why


def test_message_uses_detected_facts():
    rendered = messages.render("E_NO_FIT", need="600 KiB", have="512 KiB")
    assert "600 KiB" in rendered.what and "512 KiB" in rendered.what


def test_not_in_dfu_message():
    rendered = messages.render("E_NOT_IN_DFU", timeout=20, instructions=messages.GENERIC_DFU_INSTRUCTIONS)
    assert rendered.what == "You're not in DFU mode."
    assert "BOOT" in rendered.fix


def test_every_code_used_in_source_exists():
    used = set()
    for path in SRC.glob("*.py"):
        used |= set(re.findall(r'"([EWI]_[A-Z_]+)"', path.read_text()))
    assert used - set(messages.CATALOG) == set()
    assert set(messages.CATALOG) - used == set(), "unused messages"


# --- profiles and system -----------------------------------------------------
def test_profiles_are_optional_and_only_descriptive(tmp_path):
    assert profiles.find_profile("NO_SUCH_BOARD") is None
    builtin = profiles.load_profiles()
    assert "BETAFPVG473_V3" in builtin
    user = tmp_path / "profiles"
    user.mkdir()
    (user / "x.toml").write_text('board = "MYBOARD"\nname = "Mine"\naddress = "0x1"\n'
                                 '[[warnings]]\nfirmware_target = "OTHER"\ntext = "careful"\n')
    mine = profiles.find_profile("MYBOARD", user)
    assert mine.name == "Mine" and not hasattr(mine, "address")
    assert mine.warnings_for("OTHER") == ["careful"] and mine.warnings_for("MYBOARD") == []


def test_udev_rules_are_built_from_the_detected_device():
    dev = detect.UsbDevice("9-1", "aaaa", "bbbb", "", "", "", 9, 4, True, None)
    rule = system.udev_rule_for_dfu(dev)
    assert 'ATTR{idVendor}=="aaaa"' in rule and 'ATTR{idProduct}=="bbbb"' in rule and "uaccess" in rule


def test_lock_blocks_a_second_flash(settings):
    first, second = system.FlashLock(settings), system.FlashLock(settings)
    first.acquire()
    with pytest.raises(UserError) as err:
        second.acquire()
    assert err.value.code == "E_LOCKED"
    first.release()
    second.acquire()
    second.release()


def test_missing_dfu_util(settings):
    settings.dfu_util = "definitely-not-installed-dfu-util"
    with pytest.raises(UserError) as err:
        system.find_dfu_util(settings)
    assert err.value.code == "E_DFU_UTIL_MISSING"


# --- no device-specific constants in the program ---------------------------------
@pytest.mark.parametrize("pattern,what", [
    (r"0483|df11|2e3c", "a USB vendor/product ID"),
    (r"0x0?8000000", "a flash address"),
    (r"/dev/tty|ttyACM|ttyUSB", "a serial device name"),
    (r"3559333A3235", "a device serial number"),
    (r"(?<![A-Za-z])-a\", \"0\"", "a fixed alternate interface"),
])
def test_no_device_specific_constants_in_source(pattern, what):
    offenders = []
    for path in SRC.glob("*.py"):
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            if re.search(pattern, line, re.IGNORECASE):
                offenders.append(f"{path.name}:{number}: {line.strip()}")
    assert not offenders, f"{what} is hard-coded:\n" + "\n".join(offenders)


# --- serial errors, backup completeness, configuration ---------------------------------
def test_serial_errors_become_explained_messages():
    class Dead:
        in_waiting = 0
        timeout = 0

        def write(self, data):
            raise OSError(5, "Input/output error")

        def read(self, count):
            raise OSError(5, "Input/output error")

        def flush(self):
            pass

    transport = msp.SerialTransport.__new__(msp.SerialTransport)
    transport.device, transport._port = "some-port", Dead()
    for call in (lambda: transport.write(b"x"), lambda: transport.read_available(0.1)):
        with pytest.raises(UserError) as err:
            call()
        assert err.value.code == "E_SERIAL_LOST" and "some-port" in err.value.rendered.what


class PausingCli:
    """A command line that stops for a moment right after a line starting with "# ",
    which looks exactly like the prompt."""

    DIFF = b"diff all\r\n# version\r\n# Betaflight / X\r\n\r\n# master\r\nset a = 1\r\nset b = 2\r\nsave\r\n\r\n# "

    def __init__(self, pause):
        self.pause, self.queue, self.line, self.resume_at = pause, [], bytearray(), 0.0

    def write(self, data):
        import time

        for byte in data:
            if byte != 10:
                self.line.append(byte)
                continue
            text, self.line = bytes(self.line), bytearray()
            if text == b"diff all":
                cut = self.DIFF.index(b"# master") + 2
                self.queue += [self.DIFF[:cut], None, self.DIFF[cut:]]
            else:
                self.queue.append(text + b"\r\n\r\n# ")  # echoed only once output has ended
            self.resume_at = time.monotonic()

    def read_available(self, timeout):
        import time

        if not self.queue:
            time.sleep(0.005)
            return b""
        if self.queue[0] is None:
            if time.monotonic() - self.resume_at < self.pause:
                time.sleep(0.005)
                return b""
            self.queue.pop(0)
        self.resume_at = time.monotonic()
        return self.queue.pop(0)

    def close(self):
        pass


def test_backup_is_complete_even_when_output_pauses_at_a_prompt_lookalike():
    session = msp.CliSession(PausingCli(pause=0.3), timeout=5.0, idle=0.05)
    text = session.command("diff all")
    assert text.splitlines()[-1] == "save"
    assert "set a = 1" in text and "set b = 2" in text and "# master" in text
    assert "fpv-flasher end" not in text


def test_backup_fails_when_the_end_of_output_cannot_be_confirmed():
    class Mute(PausingCli):
        def write(self, data):
            if b"fpv-flasher end" not in data:
                super().write(data)

    session = msp.CliSession(Mute(pause=0.0), timeout=0.6, idle=0.05)
    with pytest.raises(UserError) as err:
        backup.collect(session, with_dump=False)
    assert err.value.code == "E_BACKUP_FAILED"


@pytest.mark.parametrize("line, part", [
    ('stall_timeout = "90"', "stall_timeout"),
    ("msp_timeout = true", "msp_timeout"),
    ("reconnect_timeout = -5", "reconnect_timeout"),
    ("min_free_bytes = 1.5", "min_free_bytes"),
    ("dfu_util = 7", "dfu_util"),
    ("this is not toml", ""),
])
def test_bad_config_is_refused_with_an_explanation(tmp_path, line, part):
    from fpv_flasher.config import load_settings

    path = tmp_path / "config.toml"
    path.write_text(line + "\n")
    with pytest.raises(UserError) as err:
        load_settings(path)
    assert err.value.code == "E_CONFIG" and part in err.value.rendered.why


def test_good_config_is_loaded_with_the_right_types(tmp_path):
    from fpv_flasher.config import load_settings

    path = tmp_path / "config.toml"
    path.write_text('stall_timeout = 120\nmin_free_bytes = 1000\ndfu_util = "/opt/dfu-util"\nunknown = 1\n')
    settings = load_settings(path)
    assert settings.stall_timeout == 120.0 and isinstance(settings.stall_timeout, float)
    assert settings.min_free_bytes == 1000 and settings.dfu_util == "/opt/dfu-util"


# --- smaller correctness fixes ---------------------------------------------------------
def test_decode_is_not_stalled_by_something_that_looks_like_a_header():
    good = b"$M>\x02\x03\x19\x0c" + bytes([2 ^ 3 ^ 0x19 ^ 0x0C])
    assert msp.decode_frame(b"$M>\xf0" + good) == (3, b"\x19\x0c", False)


def test_a_device_that_refuses_requests_is_not_identified():
    class Refuser:
        def __init__(self):
            self.out = b""

        def write(self, data):
            self.out = b"$M!\x00" + data[4:5] + data[4:5]  # error reply, empty payload

        def read_available(self, timeout):
            data, self.out = self.out, b""
            return data

        def close(self):
            pass

    with pytest.raises(UserError) as err:
        msp.MspClient(Refuser(), 0.2, "port").identify()
    assert err.value.code == "E_NO_MSP"


@pytest.mark.parametrize("board", ["��", "AB", ""])
def test_a_meaningless_board_name_never_counts_as_a_match(board):
    from fpv_flasher import firmware

    image = firmware.FirmwareImage(Path("x.bin"), "bin", [(None, b"\x00AB\x00 anything \x00")], "", "", None, None)
    assert firmware.match_target(board, image)[0] == firmware.UNKNOWN


def test_layout_without_a_size_unit():
    from fpv_flasher.dfu import parse_layout

    layout = parse_layout("@Flash /0x08000000/8*128g")
    assert layout is not None and layout.segments[0].page_size == 128
    assert layout.erase_range(0x08000000 + 100, 100) == (0x08000000, 0x08000000 + 256)


def test_sudo_refuses_a_tool_other_users_could_replace(tmp_path):
    mine = tmp_path / "dfu-util"
    mine.write_text("#!/bin/sh\n")
    with pytest.raises(UserError) as err:
        system.check_safe_for_sudo(str(mine))
    assert err.value.code == "E_SUDO_UNSAFE_TOOL"


def test_a_failed_backup_leaves_nothing_that_looks_like_a_backup(tmp_path, monkeypatch):
    ident = msp.FcIdentity(board_name="B")
    monkeypatch.setattr(backup.json, "dumps", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left")))
    with pytest.raises(UserError):
        backup.save(tmp_path, {"version.txt": "v\n", "diff_all.txt": "a\nb\n"}, ident, "9-1", "")
    assert list(tmp_path.iterdir()) == []


# --- command line ---------------------------------------------------------------------
@pytest.fixture
def screen(monkeypatch):
    import io

    from rich.console import Console

    from fpv_flasher import cli

    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, width=200, highlight=False))
    return out


def test_brackets_in_names_are_shown_not_interpreted(screen):
    from fpv_flasher import cli

    cli.show_message(messages.render("E_FILE_MISSING", file="dir[bold]/fw[/].hex"))
    from fpv_flasher.plan import PlanView

    view = PlanView(board="B", profile="", current_firmware="Betaflight 1", file=Path("fw[red]x[bold].hex"),
                    file_version=None, file_sha256="00", port_path="1-1", usb_id="1234:abcd", dfu_serial="",
                    memory_name="Flash", interface=0, region_size=4096, writes=((0x1000, 16),),
                    address_source="hex", start_address=0x1000, erase=((0x1000, 0x2000),), erased_undefined=0,
                    full_erase=False, readback=False, backup_dir=None, commands=(("dfu-util", "-D", "[/]"),),
                    warnings=("odd [/] warning",), confirm_word="FLASH")
    cli.RichUi().plan(view)
    text = screen.getvalue()
    assert "dir[bold]/fw[/].hex" in text and "fw[red]x[bold].hex" in text and "odd [/] warning" in text


def test_unexpected_problem_never_shows_a_traceback(screen):
    import typer

    from fpv_flasher import cli

    @cli.guarded
    def boom():
        raise RuntimeError("bad [/] thing")

    with pytest.raises(typer.Exit) as err:
        boom()
    assert err.value.exit_code == 2
    assert "bad [/] thing" in screen.getvalue() and "Traceback" not in screen.getvalue()


def test_end_of_input_at_a_prompt_means_no(screen, monkeypatch):
    from rich.prompt import PromptBase

    from fpv_flasher import cli

    def closed(*args, **kwargs):
        raise EOFError

    monkeypatch.setattr(PromptBase, "ask", classmethod(lambda cls, *a, **k: closed()))
    ui = cli.RichUi()
    assert ui.ask_text(Question("k", "Type FLASH", "FLASH")) is None and ui.confirm(Question("k", "Sure?")) is False


def test_version_option_works_without_a_command():
    from typer.testing import CliRunner

    from fpv_flasher import __version__, cli

    result = CliRunner().invoke(cli.app, ["--version"])
    assert result.exit_code == 0 and __version__ in result.output


# --- transfer verdicts, families, HEX records, udev install ------------------------------
def _run(output, code=0, **flags):
    from fpv_flasher.dfu import RunResult

    return RunResult([], code, output, **flags)


OK_TEXT = "Downloading element to address = 0x1, size = 4\nErase    done.\nDownload\t[==] 100% 4 bytes\nDownload done.\nFile downloaded successfully\n"


@pytest.mark.parametrize("runs, full_erase, expected", [
    ([_run(OK_TEXT)], False, "CONFIRMED"),
    ([_run(OK_TEXT), _run(OK_TEXT + "Submitting leave request...\ndfu-util: Error during download get_status\n", 74)], False, "CONFIRMED"),
    ([_run("Download\t[==] 100% 4 bytes\n")], False, "UNCERTAIN"),
    ([_run(OK_TEXT, 70)], False, "UNCERTAIN"),
    ([_run("dfu-util: No DFU capable USB device available\n", 74)], False, "NOT_STARTED"),
    ([_run("Opening DFU capable USB device...\n", None, cancelled=True)], False, "CANCELLED_UNTOUCHED"),
    ([_run(OK_TEXT), _run("", None, cancelled=True)], False, "CANCELLED"),  # block 1 is already written
    ([_run("Erase   \t[=  ]  20% 1 bytes\n", None, stalled=True)], False, "STALLED"),
    ([_run("Performing mass erase, this can take a moment\ndfu-util: Error\n", 74)], True, "ERASE_INTERRUPTED"),
    ([_run("Downloading element to address = 0x1, size = 4\nDownload\t[= ] 40% 1 bytes\ndfu-util: Error during download\n", 74)], True, "INTERRUPTED"),
])
def test_transfer_verdicts(runs, full_erase, expected):
    from fpv_flasher.classify import Transfer, classify_transfer

    assert classify_transfer(runs, full_erase) is Transfer[expected]


def test_families_hold_what_is_firmware_specific():
    from fpv_flasher import families

    bf = families.family_for("BTFL")
    assert bf.restarts_to_dfu and bf.format_version(26, 6, 2) == "2026.6.2" and bf.format_version(4, 5, 1) == "4.5.1"
    assert not families.family_for("INAV").restarts_to_dfu
    unknown = families.family_for("ZZZZ")
    assert not unknown.restarts_to_dfu and unknown.format_version(26, 1, 0) == "26.1.0"
    assert families.parse_file_name("betaflight_2026.6.2_STM32G474_MYBOARD_V3_06f80064") == ("2026.6.2", "MYBOARD_V3")
    assert families.parse_file_name("something_else") == (None, None)


def _hex_line(count, offset, rtype, payload):
    body = bytes([count, offset >> 8, offset & 0xFF, rtype]) + payload
    return ":" + (body + bytes([(-sum(body)) & 0xFF])).hex().upper()


@pytest.mark.parametrize("lines, part", [
    ([_hex_line(2, 0, 2, b"\x10\x00"), _hex_line(4, 0xFFFE, 0, b"abcd"), _hex_line(0, 0, 1, b"")], "end of its segment"),
    ([_hex_line(2, 0, 4, b"\xff\xff"), _hex_line(4, 0xFFFE, 0, b"abcd"), _hex_line(0, 0, 1, b"")], "32-bit"),
    ([_hex_line(1, 0, 0, b"a"), _hex_line(1, 0, 1, b"x")], "end-of-file"),
    ([_hex_line(2, 0, 5, b"ab"), _hex_line(1, 0, 0, b"a"), _hex_line(0, 0, 1, b"")], "start-address"),
])
def test_malformed_hex_records_are_refused(lines, part):
    from fpv_flasher.firmware import parse_intel_hex

    with pytest.raises(UserError) as err:
        parse_intel_hex("\n".join(lines) + "\n")
    assert err.value.code == "E_HEX_CORRUPT" and part in err.value.rendered.what


def test_hex_segment_and_start_records_and_out_of_order_data():
    from fpv_flasher.firmware import normalize_segments, parse_intel_hex

    text = "\n".join([
        _hex_line(2, 0, 2, b"\x10\x00"),       # segment base 0x10000
        _hex_line(2, 0x0010, 0, b"cd"),        # 0x10010, given before ...
        _hex_line(2, 0x0000, 0, b"ab"),        # ... 0x10000
        _hex_line(4, 0, 3, b"\x00\x00\x00\x00"),
        _hex_line(4, 0, 5, b"\x00\x01\x00\x00"),
        _hex_line(0, 0, 1, b""),
    ]) + "\n"
    assert normalize_segments(parse_intel_hex(text)) == [(0x10000, b"ab"), (0x10010, b"cd")]


def test_udev_rules_are_installed_with_sudo_and_reloaded(tmp_path, monkeypatch):
    rule_file = tmp_path / "70-test.rules"
    rule_file.write_text("# Written by fpv-flasher\nEXISTING RULE\n")
    calls = []

    class Done:
        returncode = 0

    def run(cmd, input=None, **kwargs):
        calls.append((cmd, input))
        return Done()

    monkeypatch.setattr(system.subprocess, "run", run)
    assert system.install_udev_rules(["NEW RULE", "EXISTING RULE"], rule_file)
    assert [c[0][:2] for c in calls] == [["sudo", "tee"], ["sudo", "udevadm"], ["sudo", "udevadm"]]
    written = calls[0][1]
    assert written.count("EXISTING RULE") == 1 and "NEW RULE" in written  # merged, not duplicated
    assert calls[0][0][2] == str(rule_file)
    assert "--subsystem-match=usb" in calls[2][0]  # only the devices concerned are re-triggered

    Done.returncode = 1
    assert not system.install_udev_rules(["NEW RULE"], rule_file)
