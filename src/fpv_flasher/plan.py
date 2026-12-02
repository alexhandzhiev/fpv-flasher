"""Turning a firmware file and a device's memory layout into a fixed plan for the write."""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path

from .dfu import DfuAlt, DfuUtil, Layout
from .firmware import FirmwareImage, format_size
from .gate import Gate, PreflightError
from .messages import Rendered, UserError
from .msp import FcIdentity


@dataclass
class Part:
    """One continuous block that will be written in one dfu-util run."""

    address: int
    data: bytes
    path: Path | None = None
    sha256: str = ""
    defined: int = 0  # bytes that come from the file (the rest fills a gap inside a page)
    blocks: int = 1   # blocks of the file written together because they share an erase page


@dataclass
class DfuTarget:
    alt: DfuAlt
    parts: list[Part]
    region_size: int  # size of the flash area the firmware goes into

    @property
    def address(self) -> int:
        return self.parts[0].address

    @property
    def size(self) -> int:
        return sum(len(part.data) for part in self.parts)


_BLANK = 0xFF  # erased flash reads as 0xFF


def plan_parts(layout: Layout, segments: list[tuple[int, bytes]]) -> list[Part]:
    """Turn the file's blocks into write operations.

    Blocks stay separate, so flash the file does not define is never erased or written
    (stored settings live in such an area). Two blocks that share an erase page must be
    written together, because erasing the page for one would destroy the other; the gap
    between them is then filled with blank-flash values.
    """
    merged: list[tuple[int, bytearray]] = []
    counts: list[tuple[int, int]] = []  # (bytes from the file, blocks) per merged part
    for address, data in segments:
        if merged:
            start, body = merged[-1]
            end = start + len(body)
            page = layout.page_start(end - 1)
            if address == end or (page is not None and page == layout.page_start(address)):
                body.extend(bytes([_BLANK]) * (address - end))
                body.extend(data)
                counts[-1] = (counts[-1][0] + len(data), counts[-1][1] + (address != end))
                continue
        merged.append((address, bytearray(data)))
        counts.append((len(data), 1))
    return [Part(address, bytes(body), defined=defined, blocks=blocks)
            for (address, body), (defined, blocks) in zip(merged, counts)]


@dataclass(frozen=True)
class FlashPlan:
    """Everything a write will do, fixed at the moment the preflight gate passed.

    build_plan is the only place one is made, and it refuses unless the gate passed. The code
    that writes takes a FlashPlan and nothing else, so no write can start any other way.
    """

    alt: DfuAlt
    parts: tuple[Part, ...]              # by address
    commands: tuple[tuple[str, ...], ...]  # dfu-util runs, in the order they happen
    start_address: int                   # where the bootloader is told to start the firmware
    erase: tuple[tuple[int, int], ...]   # page ranges erased (empty for a full-chip erase)
    erased_undefined: int                # erased bytes the file does not define
    full_erase: bool
    readback: bool

    @property
    def merged(self) -> bool:
        return any(part.blocks > 1 for part in self.parts)


def build_plan(gate: Gate, dfu: DfuUtil, target: "DfuTarget | None", full_erase: bool, readback: bool) -> FlashPlan:
    if target is None or not gate.passed:
        raise PreflightError("E_PREFLIGHT_DFU", gate.checks)
    parts = tuple(sorted(target.parts, key=lambda part: part.address))
    # The block at the lowest address is written last. dfu-util tells the bootloader to start
    # the firmware at the address of the run that carries ":leave", and that must be the start
    # of the firmware (its vector table), not a later block. Writing it last also means the
    # flight controller cannot start a half-written firmware.
    order = parts[1:] + parts[:1]
    commands = tuple(
        tuple(dfu.download_command(target.alt, part.address, part.path,
                                   leave=not readback and index == len(order) - 1,
                                   full_erase=full_erase and index == 0))
        for index, part in enumerate(order)
    )
    ranges = tuple(target.alt.layout.erase_range(part.address, len(part.data)) for part in parts)
    undefined = sum(end - start for start, end in ranges) - sum(part.defined for part in parts)
    return FlashPlan(target.alt, parts, commands, parts[0].address, () if full_erase else ranges,
                     0 if full_erase else undefined, full_erase, readback)


def resolve_target(alts: list[DfuAlt], image: FirmwareImage) -> DfuTarget:
    with_layout = [a for a in alts if a.layout is not None]
    segments = image.segments
    if segments[0][0] is None:
        # A .bin does not say where it belongs: use the device's flash area if there is exactly one.
        regions = [(alt, start, size) for alt in with_layout for start, size in alt.layout.flash_regions()]
        if not regions:
            raise UserError("E_NO_LAYOUT")
        if len(regions) != 1:
            raise UserError("E_ADDRESS_AMBIGUOUS", count=len(regions))
        segments = [(regions[0][1], segments[0][1])]
    first = segments[0][0]
    for alt in with_layout:
        if alt.layout.writable_span(first) > 0:
            break
    else:
        raise UserError("E_NO_ALT", address=f"{first:#010x}")
    region_size = next((size for start, size in alt.layout.flash_regions() if start <= first < start + size), 0)
    return DfuTarget(alt, plan_parts(alt.layout, segments), region_size)


@dataclass(frozen=True)
class PlanView:
    """What a flash will do, as facts for the user to read before confirming.

    A front end lays these out as it likes; rows() is the wording the command line uses.
    """

    board: str | None             # as reported by the flight controller; None in DFU mode
    profile: str
    current_firmware: str | None
    file: Path
    file_version: str | None      # from the file name
    file_sha256: str
    port_path: str
    usb_id: str
    dfu_serial: str
    memory_name: str
    interface: int
    region_size: int
    writes: tuple[tuple[int, int], ...]  # (address, bytes), by address
    address_source: str           # "hex", "option" (--address) or "device"
    start_address: int
    erase: tuple[tuple[int, int], ...]   # (start, end) page ranges; empty for a full-chip erase
    erased_undefined: int
    full_erase: bool
    readback: bool
    backup_dir: Path | None
    commands: tuple[tuple[str, ...], ...]
    warnings: tuple[Rendered | str, ...]
    confirm_word: str             # what the user must type for the write to start

    @property
    def command_text(self) -> str:
        return "\n  ".join(shlex.join(command) for command in self.commands)

    def rows(self) -> list[tuple[str, str]]:
        where = {"hex": "from the HEX file", "option": "--address"}.get(self.address_source,
                                                                        "start of the device flash")
        if self.full_erase:
            erase = "WHOLE CHIP, including all settings (--full-erase)"
            untouched = "nothing: the whole chip is erased"
        else:
            erase = "; ".join(f"{start:#010x}-{end - 1:#010x} ({format_size(end - start)})"
                              for start, end in self.erase)
            erase += " (whole pages, as the device erases them)"
            untouched = ("everything outside the erased ranges; stored settings can survive there, "
                         "and the new firmware decides whether to keep or reset them")
            if self.erased_undefined:
                erase += (f". {format_size(self.erased_undefined)} of that is not defined by the file "
                          "and is left blank")
        version = f" (version {self.file_version} from file name)" if self.file_version else ""
        return [
            ("Flight controller", f"{self.board} (reported by the flight controller)" if self.board
             else "unknown (DFU mode cannot report it)"),
            ("Profile", self.profile or "none"),
            ("Current firmware", self.current_firmware or "unknown"),
            ("New firmware", self.file.name + version),
            ("File sha256", self.file_sha256),
            ("Device", f"USB port {self.port_path}, [{self.usb_id}], serial {self.dfu_serial or 'none'} (detected)"),
            ("Memory area", f"{self.memory_name}, interface {self.interface}, "
                            f"{format_size(self.region_size)} (from device)"),
            ("Write", "; ".join(f"{format_size(size)} at {address:#010x}" for address, size in self.writes)
             + f" ({where})"),
            ("Start from", f"{self.start_address:#010x} (the first block; written last)" if len(self.writes) > 1
             else f"{self.start_address:#010x}"),
            ("Erase", erase),
            ("Left untouched", untouched),
            ("Read-back check", "yes (experimental)" if self.readback else "no"),
            ("Backup", str(self.backup_dir) if self.backup_dir else "NONE"),
        ]


def describe(plan: FlashPlan, target: DfuTarget, image: FirmwareImage, identity: FcIdentity | None,
             profile_name: str, backup_dir: Path | None, port_path: str, address_given: bool,
             warnings: list[Rendered | str], confirm_word: str) -> PlanView:
    """The plan as the user will be shown it. Facts only: no decisions."""
    source = "hex" if image.fmt == "hex" else "option" if address_given else "device"
    return PlanView(
        board=identity.board if identity else None, profile=profile_name,
        current_firmware=identity.firmware if identity else None,
        file=image.source, file_version=image.name_version, file_sha256=image.source_sha256,
        port_path=port_path, usb_id=f"{plan.alt.vid}:{plan.alt.pid}", dfu_serial=plan.alt.serial or "",
        memory_name=plan.alt.layout.name, interface=plan.alt.alt, region_size=target.region_size,
        writes=tuple((part.address, len(part.data)) for part in plan.parts), address_source=source,
        start_address=plan.start_address, erase=plan.erase, erased_undefined=plan.erased_undefined,
        full_erase=plan.full_erase, readback=plan.readback, backup_dir=backup_dir,
        commands=plan.commands, warnings=tuple(warnings), confirm_word=confirm_word)
