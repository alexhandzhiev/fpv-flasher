"""MSP identification and the Betaflight text CLI over a serial transport."""

from __future__ import annotations

import errno
import logging
import re
import termios
import time
from dataclasses import dataclass
from typing import Protocol

from .families import BETAFLIGHT, Family, family_for
from .messages import UserError

log = logging.getLogger(__name__)

MSP_API_VERSION = 1
MSP_FC_VARIANT = 2
MSP_FC_VERSION = 3
MSP_BOARD_INFO = 4
MSP_BUILD_INFO = 5
MSP2_GET_TEXT = 0x3006
TEXT_BUILD_KEY = 5  # which text MSP2_GET_TEXT returns
MSP2_SENSOR_CONFIG_ACTIVE = 0x300A
# The sensors that reply lists first, in its order. For these four, every firmware version
# uses 0 and 1 for "default" and "none", and 255 for "not built in": none is a detected sensor.
SENSOR_NAMES = ("gyro", "accelerometer", "barometer", "compass")
_NOT_DETECTED = (0, 1, 0xFF)
_BUILD_INFO_FIXED = 26  # date, time and revision; newer firmware adds its build options after them

VARIANT_BETAFLIGHT = BETAFLIGHT.variant


class Transport(Protocol):
    def write(self, data: bytes) -> None: ...
    def read_available(self, timeout: float) -> bytes: ...
    def close(self) -> None: ...


class SerialTransport:
    def __init__(self, device: str, baudrate: int) -> None:
        import serial

        self.device = device
        try:
            self._port = serial.Serial(device, baudrate, timeout=0.1, write_timeout=2, exclusive=True)
        except serial.SerialException as exc:
            code = getattr(exc, "errno", None)
            text = str(exc).lower()
            if code == errno.EACCES or "permission denied" in text:
                raise UserError("E_NO_ACCESS_SERIAL", port=device) from None
            if code == errno.EBUSY or "busy" in text or "lock" in text:
                raise UserError("E_PORT_BUSY", port=device) from None
            raise UserError("E_NO_MSP", port=device) from None

    def _lost(self, exc: Exception) -> UserError:
        log.info("serial error on %s: %r", self.device, exc)
        return UserError("E_SERIAL_LOST", port=self.device)

    def write(self, data: bytes) -> None:
        # OSError covers pyserial's SerialException and termios errors: the device went away,
        # restarted, or another program disturbed the port.
        try:
            self._port.write(data)
            self._port.flush()
        except (OSError, ValueError, termios.error) as exc:
            raise self._lost(exc) from None

    def read_available(self, timeout: float) -> bytes:
        try:
            self._port.timeout = timeout
            return self._port.read(self._port.in_waiting or 1)
        except (OSError, ValueError, TypeError, termios.error) as exc:
            raise self._lost(exc) from None

    def close(self) -> None:
        try:
            self._port.close()
        except Exception:  # noqa: BLE001 - the device may already be gone
            pass


@dataclass
class FcIdentity:
    variant: str = ""
    version: str = ""
    api: str = ""
    board_id: str = ""
    target_name: str = ""
    board_name: str = ""
    manufacturer: str = ""
    build_date: str = ""
    git_revision: str = ""
    # What the firmware was built with, as its build service numbers the options, and the
    # service's name for that exact build. Both empty when the firmware does not report them.
    build_options: tuple[int, ...] = ()
    build_key: str = ""
    # The sensor the firmware found in each place of SENSOR_NAMES, as it numbers them. Empty
    # when the firmware does not say.
    sensors: tuple[int, ...] = ()

    @property
    def detected_sensors(self) -> tuple[str, ...]:
        return tuple(name for name, found in zip(SENSOR_NAMES, self.sensors) if found not in _NOT_DETECTED)

    @property
    def board(self) -> str:
        """The board target: the most specific name the FC reports."""
        return self.board_name or self.target_name or self.board_id

    @property
    def firmware(self) -> str:
        return f"{self.family.name} {self.version}".strip()

    @property
    def family(self) -> Family:
        return family_for(self.variant)

    @property
    def is_betaflight(self) -> bool:
        return self.variant == VARIANT_BETAFLIGHT


def encode_request(command: int, payload: bytes = b"") -> bytes:
    body = bytes([len(payload), command]) + payload
    checksum = 0
    for byte in body:
        checksum ^= byte
    return b"$M<" + body + bytes([checksum])


def decode_frame(buffer: bytes) -> tuple[int, bytes, bool] | None:
    """Find one complete MSP v1 reply in buffer: (command, payload, is_error) or None."""
    start = 0
    while True:
        start = buffer.find(b"$M", start)
        if start < 0 or len(buffer) < start + 6:
            return None
        direction = buffer[start + 2 : start + 3]
        if direction not in (b">", b"!"):
            start += 2
            continue
        size, command = buffer[start + 3], buffer[start + 4]
        end = start + 5 + size
        if len(buffer) < end + 1:
            # Not all here yet, or noise that only looks like a header: a real reply may
            # still follow, so keep looking instead of waiting for bytes that may never come.
            start += 2
            continue
        checksum = 0
        for byte in buffer[start + 3 : end]:
            checksum ^= byte
        if checksum == buffer[end]:
            return command, bytes(buffer[start + 5 : end]), direction == b"!"
        start += 2


def _crc8_dvb_s2(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0xD5) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def encode_request_v2(command: int, payload: bytes = b"") -> bytes:
    body = bytes([0]) + command.to_bytes(2, "little") + len(payload).to_bytes(2, "little") + payload
    return b"$X<" + body + bytes([_crc8_dvb_s2(body)])


def decode_frame_v2(buffer: bytes) -> tuple[int, bytes, bool] | None:
    """Find one complete MSP v2 reply in buffer: (command, payload, is_error) or None."""
    start = 0
    while True:
        start = buffer.find(b"$X", start)
        if start < 0 or len(buffer) < start + 9:
            return None
        direction = buffer[start + 2 : start + 3]
        size = int.from_bytes(buffer[start + 6 : start + 8], "little")
        end = start + 8 + size
        if direction in (b">", b"!") and len(buffer) > end and _crc8_dvb_s2(buffer[start + 3 : end]) == buffer[end]:
            command = int.from_bytes(buffer[start + 4 : start + 6], "little")
            return command, bytes(buffer[start + 8 : end]), direction == b"!"
        start += 2


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data, self.pos = data, 0

    def take(self, count: int) -> bytes:
        chunk = self.data[self.pos : self.pos + count]
        self.pos += count
        return chunk

    def u8(self) -> int:
        chunk = self.take(1)
        return chunk[0] if chunk else 0

    def text(self, count: int) -> str:
        return self.take(count).decode("ascii", "replace").strip("\x00 ")

    def pstr(self) -> str:
        return self.text(self.u8())


def format_version(variant: str, major: int, minor: int, patch: int) -> str:
    return family_for(variant).format_version(major, minor, patch)


class MspClient:
    def __init__(self, transport: Transport, timeout: float, port: str = "") -> None:
        self.transport, self.timeout, self.port = transport, timeout, port

    def request(self, command: int, payload: bytes = b"") -> bytes:
        self.transport.write(encode_request(command, payload))
        deadline = time.monotonic() + self.timeout
        buffer = bytearray()
        while time.monotonic() < deadline:
            buffer += self.transport.read_available(0.1)
            frame = decode_frame(bytes(buffer))
            if frame is None:
                continue
            got, data, is_error = frame
            if got != command:
                del buffer[: buffer.find(b"$M") + 2]
                continue
            if is_error:
                # The device understood MSP but refused this request: it cannot be identified.
                raise UserError("E_NO_MSP", port=self.port)
            return data
        raise UserError("E_NO_MSP", port=self.port)

    def request_v2(self, command: int, payload: bytes = b"") -> bytes | None:
        """An MSP v2 request for something optional: None when the firmware does not answer it."""
        self.transport.write(encode_request_v2(command, payload))
        deadline = time.monotonic() + self.timeout
        buffer = bytearray()
        while time.monotonic() < deadline:
            buffer += self.transport.read_available(0.1)
            frame = decode_frame_v2(bytes(buffer))
            if frame is None:
                continue
            got, data, is_error = frame
            return None if got != command or is_error else data
        return None

    def text(self, kind: int) -> str:
        """One of the texts newer firmware keeps (MSP2_GET_TEXT). Empty when it has none to give."""
        data = self.request_v2(MSP2_GET_TEXT, bytes([kind]))
        if data is None or len(data) < 2 or data[0] != kind:
            return ""
        return data[2 : 2 + data[1]].decode("ascii", "replace").strip("\x00 ")

    def identify(self) -> FcIdentity:
        ident = FcIdentity()
        api = self.request(MSP_API_VERSION)
        if len(api) >= 3:
            ident.api = f"{api[1]}.{api[2]}"
        ident.variant = self.request(MSP_FC_VARIANT)[:4].decode("ascii", "replace").strip("\x00 ")
        version = self.request(MSP_FC_VERSION)
        if len(version) >= 3:
            ident.version = format_version(ident.variant, version[0], version[1], version[2])
        board = _Reader(self.request(MSP_BOARD_INFO))
        ident.board_id = board.text(4)
        board.take(2)  # hardware revision
        board.u8()  # board type
        board.u8()  # target capabilities
        ident.target_name = board.pstr()
        ident.board_name = board.pstr()
        ident.manufacturer = board.pstr()
        build = _Reader(self.request(MSP_BUILD_INFO))
        date, clock = build.text(11), build.text(8)
        ident.build_date = f"{date} {clock}".strip()
        ident.git_revision = build.text(7)
        extra = build.data[_BUILD_INFO_FIXED:]
        ident.build_options = tuple(int.from_bytes(extra[i : i + 2], "little") for i in range(0, len(extra) - 1, 2))
        if extra:  # firmware that lists its options also knows which build it is
            key = self.text(TEXT_BUILD_KEY)
            ident.build_key = key if re.fullmatch(r"[0-9a-f]{32}", key) else ""
            ident.sensors = tuple((self.request_v2(MSP2_SENSOR_CONFIG_ACTIVE) or b"")[: len(SENSOR_NAMES)])
        log.info("identity on %s: %s", self.port, ident)
        return ident


class CliSession:
    """The Betaflight text CLI. Leaving it with `exit` restarts the flight controller."""

    PROMPT = b"\r\n# "

    def __init__(self, transport: Transport, timeout: float, idle: float = 0.4) -> None:
        self.transport, self.timeout, self.idle = transport, timeout, idle
        self._markers = 0
        self.active = False  # inside the command line: leaving it restarts the flight controller
        self._closed = False

    def _read_until_prompt(self, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        buffer = bytearray()
        quiet_since = time.monotonic()
        while time.monotonic() < deadline:
            chunk = self.transport.read_available(0.1)
            now = time.monotonic()
            if chunk:
                buffer += chunk
                quiet_since = now
                continue
            at_prompt = buffer.endswith(self.PROMPT) or bytes(buffer) == b"# "
            if at_prompt and now - quiet_since >= self.idle:
                return bytes(buffer)
        raise TimeoutError("the flight controller's command line did not answer in time")

    def enter(self) -> None:
        self.active = True  # from here on it may be in the command line, answer or not
        self.transport.write(b"#")
        self._read_until_prompt(self.timeout)

    def _drain(self) -> None:
        for _ in range(100):
            if not self.transport.read_available(0.05):
                return

    def _rest_of_output(self, deadline: float) -> bytes:
        """Prove a command's output has ended; return any part of it that arrived late.

        A prompt followed by silence is not proof: output lines also start with "# ", so a
        pause in the wrong place looks the same. The command line only echoes typed text once
        it has finished printing, so a marker line is sent and everything received before its
        echo still belongs to the command.
        """
        self._markers += 1
        marker = f"# fpv-flasher end {self._markers}".encode("ascii")
        self.transport.write(marker + b"\n")
        buffer = bytearray()
        quiet_since = time.monotonic()
        while time.monotonic() < deadline:
            chunk = self.transport.read_available(0.1)
            now = time.monotonic()
            if chunk:
                buffer += chunk
                quiet_since = now
                continue
            position = buffer.find(marker)
            if position >= 0 and now - quiet_since >= self.idle:
                return bytes(buffer[:position])
        raise TimeoutError("the flight controller's command line did not confirm the end of its output")

    def command(self, text: str) -> str:
        """Run one command and return its complete output."""
        self._drain()
        deadline = time.monotonic() + self.timeout
        self.transport.write(text.encode("ascii") + b"\n")
        raw = self._read_until_prompt(self.timeout)
        raw += self._rest_of_output(deadline)
        body = raw[: -len(self.PROMPT)] if raw.endswith(self.PROMPT) else raw
        lines = body.decode("utf-8", "replace").replace("\r\n", "\n").split("\n")
        if lines and lines[0].strip() == text:
            lines = lines[1:]  # drop the echoed command
        return "\n".join(lines).strip("\n") + "\n"

    def apply(self, text: str) -> str:
        """Send one line that changes something and return what the command line answered.

        The line and an end marker are sent together: the command line handles its input in
        order, so the marker's echo proves the line was dealt with, with no pause to wait out.
        """
        self._drain()
        self._markers += 1
        marker = f"# fpv-flasher end {self._markers}".encode("ascii")
        self.transport.write(text.encode("ascii", "replace") + b"\n" + marker + b"\n")
        deadline = time.monotonic() + self.timeout
        buffer = bytearray()
        while time.monotonic() < deadline:
            buffer += self.transport.read_available(0.1)
            position = buffer.find(marker)
            if position >= 0 and buffer.endswith(self.PROMPT):
                lines = bytes(buffer[:position]).decode("utf-8", "replace").replace("\r\n", "\n").split("\n")
                if lines and lines[0].strip() == text.strip():
                    lines = lines[1:]  # drop the echoed line
                return "\n".join(line for line in lines if line.strip() and line.strip() != "#")
        raise TimeoutError("the flight controller's command line did not answer in time")

    def save(self, command: str) -> None:
        """Send the firmware's command that stores the settings. It restarts by itself."""
        self.active = False  # it restarts: there is no command line left to leave
        self.transport.write(command.encode("ascii") + b"\n")

    def restart_to_dfu(self, command: str) -> None:
        """Send the firmware's own command for restarting into DFU mode (see families)."""
        self.active = False  # it restarts: there is no command line left to leave
        self.transport.write(command.encode("ascii") + b"\n")

    def exit(self) -> None:
        self.active = False
        self.transport.write(b"exit\n")

    def close(self) -> None:
        """Leave the command line if still in it, and release the port. Safe to call twice."""
        if self._closed:
            return
        self._closed = True
        try:
            if self.active:
                self.exit()
        except UserError:
            log.info("serial error while leaving the command line")
        finally:
            self.transport.close()

    def __enter__(self) -> "CliSession":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
