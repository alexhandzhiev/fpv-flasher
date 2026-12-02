"""Firmware files: Intel HEX parsing, validation, conversion and target matching.

A .hex file is always parsed here and turned into a binary image. It is never
handed to dfu-util, which would write the text of the file into flash.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .families import parse_file_name
from .messages import UserError

MATCH_LIKELY = "MATCH_LIKELY"
MISMATCH_LIKELY = "MISMATCH_LIKELY"
UNKNOWN = "UNKNOWN"

# betaflight_<version>_<mcu>_<TARGET>[_<hash>]
@dataclass
class FirmwareImage:
    source: Path
    fmt: str  # "hex" or "bin"
    # Blocks of data exactly as the file defines them: (address, data), sorted, not overlapping.
    # A .bin has one block whose address is None until it is resolved from the device.
    segments: list[tuple[int | None, bytes]]
    source_sha256: str
    image_sha256: str
    name_version: str | None = None
    name_target: str | None = None

    @property
    def size(self) -> int:
        return sum(len(data) for _, data in self.segments)

    @property
    def data(self) -> bytes:
        return b"".join(data for _, data in self.segments)

    @property
    def base_address(self) -> int | None:
        return self.segments[0][0]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


_ADDRESS_SPACE = 1 << 32


def parse_intel_hex(text: str, name: str = "file") -> list[tuple[int, bytes]]:
    """Parse Intel HEX text into (address, data) segments, validating every record."""
    segments: list[tuple[int, bytearray]] = []
    upper = 0
    segmented = False
    saw_eof = False
    saw_data = False
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        if saw_eof:
            raise UserError("E_HEX_CORRUPT", file=name, detail=f"line {lineno} comes after the end-of-file marker")
        if not line.startswith(":"):
            raise UserError("E_HEX_CORRUPT", file=name, detail=f"line {lineno} does not start with ':'")
        try:
            record = bytes.fromhex(line[1:])
        except ValueError:
            raise UserError("E_HEX_CORRUPT", file=name, detail=f"line {lineno} contains characters that are not hex") from None
        if len(record) < 5:
            raise UserError("E_HEX_CORRUPT", file=name, detail=f"line {lineno} is too short")
        count, offset, rtype = record[0], int.from_bytes(record[1:3], "big"), record[3]
        payload = record[4:-1]
        if len(payload) != count:
            raise UserError("E_HEX_CORRUPT", file=name, detail=f"line {lineno} has the wrong length")
        if sum(record) & 0xFF != 0:
            raise UserError("E_HEX_CORRUPT", file=name, detail=f"line {lineno} fails its checksum")
        if rtype == 0x00:
            if segmented:
                # In segment addressing the offset wraps inside its 64 KiB segment. No such
                # record is split here: one that would cross the end is refused instead.
                if offset + count > 0x10000:
                    raise UserError("E_HEX_CORRUPT", file=name, detail=f"line {lineno} runs past the end of its segment")
            address = upper + offset
            if address + count > _ADDRESS_SPACE:
                raise UserError("E_HEX_CORRUPT", file=name, detail=f"line {lineno} is beyond the 32-bit address range")
            saw_data = saw_data or count > 0
            if segments and segments[-1][0] + len(segments[-1][1]) == address:
                segments[-1][1].extend(payload)
            elif count:
                segments.append((address, bytearray(payload)))
        elif rtype == 0x01:
            if count:
                raise UserError("E_HEX_CORRUPT", file=name, detail=f"line {lineno} has a bad end-of-file marker")
            saw_eof = True
        elif rtype == 0x02:
            if count != 2:
                raise UserError("E_HEX_CORRUPT", file=name, detail=f"line {lineno} has a bad address record")
            upper, segmented = int.from_bytes(payload, "big") << 4, True
        elif rtype == 0x04:
            if count != 2:
                raise UserError("E_HEX_CORRUPT", file=name, detail=f"line {lineno} has a bad address record")
            upper, segmented = int.from_bytes(payload, "big") << 16, False
        elif rtype in (0x03, 0x05):
            if count != 4:
                raise UserError("E_HEX_CORRUPT", file=name, detail=f"line {lineno} has a bad start-address record")
            continue  # start address records carry no flash data
        else:
            raise UserError("E_HEX_CORRUPT", file=name, detail=f"line {lineno} has an unknown record type {rtype:#04x}")
    if not saw_eof:
        raise UserError("E_HEX_CORRUPT", file=name, detail="the end-of-file marker is missing (the file is cut short)")
    if not saw_data:
        raise UserError("E_HEX_CORRUPT", file=name, detail="it contains no firmware data")
    return [(addr, bytes(data)) for addr, data in segments]


def normalize_segments(segments: list[tuple[int, bytes]], name: str = "file") -> list[tuple[int, bytes]]:
    """Sort blocks, join the ones that touch, and refuse data that is defined twice.

    Gaps between blocks are kept: flash the file does not define is never written.
    """
    result: list[tuple[int, bytearray]] = []
    for address, data in sorted(segments, key=lambda seg: seg[0]):
        if result:
            end = result[-1][0] + len(result[-1][1])
            if address < end:
                raise UserError("E_HEX_CORRUPT", file=name, detail=f"data at {address:#010x} is defined twice")
            if address == end:
                result[-1][1].extend(data)
                continue
        result.append((address, bytearray(data)))
    return [(address, bytes(data)) for address, data in result]


def image_digest(segments: list[tuple[int | None, bytes]]) -> str:
    digest = hashlib.sha256()
    for address, data in segments:
        digest.update(f"{address}:{len(data)}:".encode())
        digest.update(data)
    return digest.hexdigest()


def _looks_like_hex_text(data: bytes) -> bool:
    head = data[:512]
    if not head.startswith(b":"):
        return False
    return all(chr(b) in "0123456789abcdefABCDEF:\r\n" for b in head)


def parse_name(path: Path) -> tuple[str | None, str | None]:
    """Best-effort (version, target) from a Betaflight-style file name. A hint only."""
    return parse_file_name(path.stem)


def load_firmware(path: Path) -> FirmwareImage:
    name = path.name
    suffix = path.suffix.lower()
    if suffix not in (".hex", ".bin"):
        raise UserError("E_FILE_TYPE", file=name)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise UserError("E_FILE_MISSING", file=str(path), detail=exc.strerror or str(exc)) from None
    version, target = parse_name(path)
    segments: list[tuple[int | None, bytes]]
    if suffix == ".hex":
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError:
            raise UserError("E_HEX_CORRUPT", file=name, detail="it is not a text file") from None
        segments = list(normalize_segments(parse_intel_hex(text, name), name))
        fmt = "hex"
    else:
        if not raw:
            raise UserError("E_BIN_EMPTY", file=name)
        if _looks_like_hex_text(raw):
            raise UserError("E_HEX_AS_BIN", file=name)
        segments, fmt = [(None, raw)], "bin"
    return FirmwareImage(
        source=path,
        fmt=fmt,
        segments=segments,
        source_sha256=sha256_bytes(raw),
        image_sha256=image_digest(segments),
        name_version=version,
        name_target=target,
    )


def store_part(data: bytes, image_dir: Path) -> Path:
    """Write one binary block to the cache (atomic). The original file is never touched."""
    image_dir.mkdir(parents=True, exist_ok=True)
    digest = sha256_bytes(data)
    final = image_dir / f"{digest[:24]}.bin"
    if final.is_file() and sha256_file(final) == digest:
        return final
    fd, tmp = tempfile.mkstemp(dir=image_dir, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, final)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return final


_MIN_BOARD_NAME = 4


def prune_images(image_dir: Path, keep: set[Path], limit: int) -> None:
    """Remove the oldest prepared binaries beyond `limit`, never one that is about to be used."""
    try:
        files = sorted((p for p in image_dir.glob("*.bin") if p not in keep), key=lambda p: p.stat().st_mtime)
        for stale in files[: max(0, len(files) + len(keep) - limit)]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass  # housekeeping only


def _contains_token(data: bytes, token: str) -> bool:
    pattern = rb"(?<![A-Za-z0-9_])" + re.escape(token.encode("ascii", "ignore")) + rb"(?![A-Za-z0-9_])"
    return re.search(pattern, data) is not None


def match_target(board: str, image: FirmwareImage) -> tuple[str, list[str]]:
    """Compare the board the FC reports with evidence in the firmware. Evidence, not proof."""
    evidence: list[str] = []
    if not board:
        return UNKNOWN, ["the flight controller did not report a board name"]
    # A name too short, or with no plain letters left, would match by accident.
    usable = len(board.encode("ascii", "ignore")) == len(board) and len(board) >= _MIN_BOARD_NAME
    in_image = usable and _contains_token(image.data, board)
    if in_image:
        evidence.append(f"the firmware contains the board name {board}")
    name_target = image.name_target
    if name_target:
        if name_target == board:
            evidence.append(f"the file name says {name_target}")
        else:
            evidence.append(f"the file name says {name_target}")
            return MISMATCH_LIKELY, evidence
    if in_image or name_target == board:
        return MATCH_LIKELY, evidence
    evidence.append("neither the file name nor the firmware contents name this board")
    return UNKNOWN, evidence


def format_size(count: int) -> str:
    if count >= 1024 * 1024:
        return f"{count / (1024 * 1024):.1f} MiB"
    if count >= 1024:
        return f"{count / 1024:.0f} KiB"
    return f"{count} bytes"
