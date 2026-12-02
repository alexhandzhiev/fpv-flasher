"""USB and serial enumeration. Devices are recognised by what they are, not by ID lists.

A DFU device is any USB device exposing the DFU interface class in DFU mode.
A flight controller in normal mode is a USB serial port that answers MSP.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# USB "Application Specific" class, "Device Firmware Upgrade" subclass, DFU-mode protocol
# (from the USB DFU specification; identifies the capability, not a particular device).
DFU_CLASS, DFU_SUBCLASS, DFU_MODE_PROTOCOL = 0xFE, 0x01, 0x02

SYSFS_USB = Path("/sys/bus/usb/devices")
DEV_ROOT = Path("/dev")


@dataclass
class UsbDevice:
    port_path: str  # e.g. "3-2" or "1-1.4"; stable while the device stays on the same port
    vid: str
    pid: str
    serial: str
    product: str
    manufacturer: str
    busnum: int
    devnum: int
    is_dfu: bool
    devnode: Path | None

    @property
    def usb_id(self) -> str:
        return f"{self.vid}:{self.pid}"

    @property
    def label(self) -> str:
        return self.product or self.manufacturer or self.usb_id


@dataclass
class SerialPort:
    device: str
    port_path: str | None
    vid: str | None
    pid: str | None
    serial: str
    description: str
    accessible: bool


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return ""


def _int(text: str, base: int = 10) -> int:
    try:
        return int(text, base)
    except ValueError:
        return 0


def list_usb_devices(sysfs: Path = SYSFS_USB, dev_root: Path = DEV_ROOT) -> list[UsbDevice]:
    """All USB devices from sysfs. Needs no special permissions."""
    devices: list[UsbDevice] = []
    if not sysfs.is_dir():
        return devices
    for entry in sorted(sysfs.iterdir()):
        name = entry.name
        if ":" in name or name.startswith("usb"):
            continue  # interfaces and root hubs
        vid = _read(entry / "idVendor")
        if not vid:
            continue
        is_dfu = False
        for iface in entry.glob(f"{name}:*"):
            triple = (
                _int(_read(iface / "bInterfaceClass"), 16),
                _int(_read(iface / "bInterfaceSubClass"), 16),
                _int(_read(iface / "bInterfaceProtocol"), 16),
            )
            if triple == (DFU_CLASS, DFU_SUBCLASS, DFU_MODE_PROTOCOL):
                is_dfu = True
        devnode = None
        for line in _read(entry / "uevent").splitlines():
            if line.startswith("DEVNAME="):
                devnode = dev_root / line.split("=", 1)[1]
        devices.append(
            UsbDevice(
                port_path=name,
                vid=vid.lower(),
                pid=_read(entry / "idProduct").lower(),
                serial=_read(entry / "serial"),
                product=_read(entry / "product"),
                manufacturer=_read(entry / "manufacturer"),
                busnum=_int(_read(entry / "busnum")),
                devnum=_int(_read(entry / "devnum")),
                is_dfu=is_dfu,
                devnode=devnode,
            )
        )
    return devices


def can_open_usb(device: UsbDevice) -> bool:
    return device.devnode is not None and os.access(device.devnode, os.R_OK | os.W_OK)


def list_serial_ports() -> list[SerialPort]:
    """USB serial ports, whatever they are named."""
    from serial.tools import list_ports

    ports: list[SerialPort] = []
    for info in list_ports.comports():
        if info.vid is None:
            continue  # not a USB device
        location = info.location or ""
        ports.append(
            SerialPort(
                device=info.device,
                port_path=location.split(":", 1)[0] or None,
                vid=f"{info.vid:04x}",
                pid=f"{info.pid:04x}" if info.pid is not None else None,
                serial=info.serial_number or "",
                description=info.product or info.description or "",
                accessible=os.access(info.device, os.R_OK | os.W_OK),
            )
        )
    return ports
