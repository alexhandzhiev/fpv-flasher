"""Shared test fixtures: a simulated flight controller, USB bus and dfu-util."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from fpv_flasher.config import Settings
from fpv_flasher.detect import SerialPort, UsbDevice
from fpv_flasher.devices import Env
from fpv_flasher.msp import encode_request

PORT_PATH = "9-1"
FAKE_TTY = "fake-serial-0"
BOARD = "TESTBOARD_V2"
# Deliberately not the address of any real test drone: proves nothing is built in.
FLASH_BASE = 0x00400000
LAYOUT = "@Internal Flash  /0x00400000/128*04Kg"


def make_hex(base: int, data: bytes, *more: tuple[int, bytes]) -> str:
    """Intel HEX text for one or more (address, data) blocks."""

    def record(count: int, offset: int, rtype: int, payload: bytes) -> str:
        body = bytes([count, offset >> 8, offset & 0xFF, rtype]) + payload
        return ":" + (body + bytes([(-sum(body)) & 0xFF])).hex().upper()

    lines = []
    for start, block in ((base, data), *more):
        for index in range(0, len(block), 16):
            address = start + index
            if index == 0 or address & 0xFFFF == 0:
                lines.append(record(2, 0, 4, (address >> 16).to_bytes(2, "big")))
            chunk = block[index : index + 16]
            lines.append(record(len(chunk), address & 0xFFFF, 0, chunk))
    lines.append(record(0, 0, 1, b""))
    return "\n".join(lines) + "\n"


NEW_REVISION = "def5678"


def firmware_bytes(board: str = BOARD, size: int = 2048, revision: str = NEW_REVISION) -> bytes:
    body = b"\x00\x20\x00\x20Betaflight\x00" + board.encode() + b"\x00" + revision.encode() + b"\x00"
    return body + bytes((i * 7) & 0xFF for i in range(size - len(body)))


def _reply(command: int, payload: bytes) -> bytes:
    request = encode_request(command, payload)
    return b"$M>" + request[3:]


def _pstr(text: str) -> bytes:
    return bytes([len(text)]) + text.encode()


class World:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir()
        self.set("mode", "normal")
        self.set("scenario", "ok")
        self.set("layout", LAYOUT)
        self.set("version", "25.12.2")
        self.set("next_version", "26.6.2")
        self.set("revision", "abc1234")
        self.set("next_revision", NEW_REVISION)
        (root / "calls.log").write_text("")
        self.variant = b"BTFL"
        self.board = BOARD
        self.serial_accessible = True
        self.usb_accessible = True
        self.cli_entered = 0
        self.build_options: tuple[int, ...] = ()  # newer firmware reports these, and a build key
        self.build_key = ""
        self.sensors = bytes([15, 14, 1, 255, 255, 255])  # gyro and accelerometer found
        self.next_sensors: bytes | None = None  # what the firmware a flash puts on reports
        self.settings_lines = ["set gyro_lpf1_static_hz = 0"]
        self.next_settings_lines: list[str] | None = None  # the settings after a flash, when they change
        self.rejected_lines: set[str] = set()  # lines its command line answers with an error
        self.pending: list[str] = []  # settings changed in the command line and not stored yet
        self.saves = 0

    def set(self, key: str, value: str) -> None:
        (self.root / key).write_text(value)

    def get(self, key: str) -> str:
        return (self.root / key).read_text().strip()

    @property
    def mode(self) -> str:
        return self.get("mode")

    def calls(self) -> list[str]:
        return [ln for ln in (self.root / "calls.log").read_text().splitlines() if ln]

    def write_calls(self) -> list[str]:
        return [c for c in self.calls() if "-D" in c.split()]

    def flashed(self) -> dict[int, bytes]:
        return {int(p.stem.split("_")[1], 16): p.read_bytes() for p in self.root.glob("flashed_*.bin")}

    # --- what the host sees ------------------------------------------------
    def list_usb(self) -> list[UsbDevice]:
        mode = self.mode
        if mode not in ("normal", "dfu"):
            return []
        return [UsbDevice(PORT_PATH, "1234", "abcd" if mode == "dfu" else "5678", "FAKESERIAL01",
                          "Fake FC", "Fake", 9, 7, mode == "dfu", None)]

    def list_serial(self) -> list[SerialPort]:
        if self.mode != "normal":
            return []
        return [SerialPort(FAKE_TTY, PORT_PATH, "1234", "5678", "FAKESERIAL01", "Fake FC", self.serial_accessible)]


class FakeFc:
    """A flight controller on a serial port: answers MSP and a small text CLI."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.cli = False
        self.out = bytearray()
        self.line = bytearray()

    def write(self, data: bytes) -> None:
        if self.world.mode != "normal":
            return
        if self.cli:
            for byte in data:
                if byte in (10, 13):
                    self._command(self.line.decode())
                    self.line.clear()
                else:
                    self.line.append(byte)
        elif data == b"#":
            self.cli = True
            self.world.cli_entered += 1
            self.world.pending = list(self._settings())
            self.out += b"\r\nEntering CLI Mode, type 'exit' to return, or 'help'\r\n\r\n# "
        elif data.startswith(b"$M<"):
            self._msp(data[4])
        elif data.startswith(b"$X<"):
            from fpv_flasher.msp import encode_request_v2

            command = int.from_bytes(data[4:6], "little")
            if command == 0x300A:
                flashed = self.world.get("version") == self.world.get("next_version")
                payload = self.world.next_sensors if flashed and self.world.next_sensors is not None else self.world.sensors
            else:
                kind = data[8]
                text = self.world.build_key.encode() if kind == 5 else b""
                payload = bytes([kind, len(text)]) + text
            self.out += b"$X>" + encode_request_v2(command, payload)[3:]

    def _command(self, text: str) -> None:
        self.out += text.encode() + b"\r\n"
        if text == "version":
            self.out += b"# Betaflight / STM32G47X (S47X) 2025.12.2 Jun  1 2026 / 12:00:00 (abc1234) MSP API: 1.47\r\n"
        elif text == "diff all":
            lines = self._settings()
            self.out += (f"# version\r\n# Betaflight / STM32G47X {self.world.get('version')}\r\n\r\n# master\r\n"
                         + "".join(line + "\r\n" for line in lines) + "save\r\n").encode()
        elif text == "dump":
            self.out += b"# dump\r\n" + b"set something = 1\r\n" * 20
        elif text == "bl":
            self.world.set("mode", "dfu")
            self.cli = False
            return
        elif text == "exit":
            self.cli = False
            return
        elif text == "save":
            self._store(self.world.pending)
            self.world.saves += 1
            self.cli = False
            return
        elif text == "defaults nosave":
            self.world.pending = []
        elif text in self.world.rejected_lines:
            self.out += b"###ERROR: INVALID NAME###\r\n"
        elif text.strip() and not text.startswith("#"):
            name = text.split("=")[0]
            self.world.pending = [line for line in self.world.pending if line.split("=")[0] != name] + [text]
        self.out += b"\r\n# "

    def _flashed(self) -> bool:
        return bool(self.world.flashed()) and self.world.next_settings_lines is not None

    def _settings(self) -> list[str]:
        return self.world.next_settings_lines if self._flashed() else self.world.settings_lines

    def _store(self, lines: list[str]) -> None:
        if self._flashed():
            self.world.next_settings_lines = list(lines)
        else:
            self.world.settings_lines = list(lines)

    def _msp(self, command: int) -> None:
        major, minor, patch = (int(x) for x in self.world.get("version").split("."))
        payloads = {
            1: bytes([0, 1, 47]),
            2: self.world.variant,
            3: bytes([major, minor, patch]),
            4: b"S47X" + bytes(2) + bytes([0, 0]) + _pstr("STM32G47X") + _pstr(self.world.board) + _pstr("TEST") + bytes(32) + bytes([0]),
            5: b"Jun  1 2026" + b"12:00:00" + self.world.get("revision").encode()
               + b"".join(option.to_bytes(2, "little") for option in self.world.build_options),
        }
        self.out += _reply(command, payloads[command])

    def read_available(self, timeout: float) -> bytes:
        if not self.out:
            time.sleep(0.002)
            return b""
        data = bytes(self.out)
        self.out.clear()
        return data

    def close(self) -> None:
        pass


class FakeUi:
    """`typed` True types exactly what was asked for, False types nothing, a string types that."""

    def __init__(self, typed: bool | str = True, confirm: bool = True, choice: int | None = 0) -> None:
        self._typed, self._confirm, self._choice = typed, confirm, choice
        self.reports, self.plans, self.messages, self.progress_events = [], [], [], []
        self.phases, self.live_checks, self.views, self.questions, self.events = [], [], [], [], []
        self.started, self.briefings = [], []
        self.asked_typed = 0
        self.word = ""  # the confirmation the workflow last asked for

    def briefing(self, items):
        self.briefings.append(list(items))

    def phase(self, phase):
        self.phases.append(phase)

    def check_started(self, stage, name):
        self.started.append((stage, name))

    def check(self, check):
        self.live_checks.append(check)

    def message(self, rendered, level=None):
        self.messages.append(rendered)

    def report(self, checks):
        self.reports.append(list(checks))

    def plan(self, view):
        self.views.append(view)
        self.plans.append((view.rows(), view.command_text, list(view.warnings)))

    def confirm(self, question):
        self.questions.append(question)
        return self._confirm

    def ask_text(self, question):
        self.questions.append(question)
        self.asked_typed += 1
        self.word = question.expects
        if isinstance(self._typed, str):
            return self._typed
        return self.word if self._typed else ""

    def choose_device(self, candidates):
        return None if self._choice is None else candidates[self._choice]

    def progress(self, event):
        self.events.append(event)
        self.progress_events.append((event.label, event.percent))

    def progress_done(self):
        pass


@pytest.fixture
def world(tmp_path, monkeypatch) -> World:
    w = World(tmp_path / "world")
    monkeypatch.setenv("FAKE_WORLD", str(w.root))
    return w


@pytest.fixture
def fake_dfu(tmp_path) -> str:
    script = tmp_path / "bin" / "dfu-util"
    script.parent.mkdir()
    source = Path(__file__).parent / "fake_dfu_util.py"
    script.write_text(f"#!{sys.executable}\n" + source.read_text())
    script.chmod(0o755)
    return str(script)


@pytest.fixture
def settings(tmp_path, fake_dfu) -> Settings:
    return Settings(
        dfu_util=fake_dfu,
        msp_timeout=0.3, cli_timeout=2.0, cli_idle=0.02,
        dfu_appear_timeout=0.5, dfu_settle_timeout=0.3, reconnect_timeout=0.5, stall_timeout=5.0, list_timeout=5.0,
        min_free_bytes=1024,
        config_dir=tmp_path / "config", cache_dir=tmp_path / "cache",
        data_dir=tmp_path / "data", state_dir=tmp_path / "state",
    )


@pytest.fixture(autouse=True)
def first_run_offer(monkeypatch):
    """The first-run offer looks at the real computer, so it is off in tests. A test that
    wants it calls what this returns."""
    from fpv_flasher import cli

    real = cli._first_run
    monkeypatch.setattr(cli, "_first_run", lambda env: None)
    return real


@pytest.fixture
def env(world, settings) -> Env:
    return Env(
        settings,
        list_usb=world.list_usb,
        list_serial=world.list_serial,
        can_open_usb=lambda dev: world.usb_accessible,
        open_transport=lambda device: FakeFc(world),
        sleep=lambda seconds: time.sleep(0.01),
    )


@pytest.fixture
def hex_file(tmp_path) -> Path:
    path = tmp_path / f"betaflight_2026.6.2_STM32G474_{BOARD}_06f80064.hex"
    path.write_text(make_hex(FLASH_BASE, firmware_bytes()))
    return path


@pytest.fixture
def terminal(env, monkeypatch):
    """Run a command as on a real terminal, where spinners and bars are live displays."""
    import io

    from typer.testing import CliRunner

    from fpv_flasher import cli

    from rich.console import Console

    monkeypatch.setattr(cli, "make_env", lambda: env)
    monkeypatch.setitem(cli.state, "json", False)
    started = []
    real_start = cli.busy.start
    monkeypatch.setattr(cli.busy, "start", lambda text: (started.append(text), real_start(text))[1])

    def invoke(*args, typed=""):
        out = io.StringIO()
        monkeypatch.setattr(cli, "console", Console(file=out, width=200, highlight=False, force_terminal=True))
        result = CliRunner().invoke(cli.app, list(args), input=typed)
        assert cli.busy.text == "" and cli.busy._live is None, "a spinner was left running"
        return result, out.getvalue(), started

    return invoke
