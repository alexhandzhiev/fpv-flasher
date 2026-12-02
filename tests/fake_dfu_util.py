"""A stand-in for dfu-util used by the tests. It never touches real hardware.

State lives in the directory named by FAKE_WORLD:
  mode      "normal" | "dfu"
  scenario  ok | leave_error | noreset | vanish | nostart | perm | badread | exit0_silent |
            mass_fail | odd_exit | hang
The printed text follows dfu-util 0.11's source (main.c, dfuse.c), including the status
banner that contains the word "error" on every healthy run.
  calls.log one line per invocation (the arguments)
  flashed_<address>.bin  what was "written" at that address
"""

import os
import sys
import time
from pathlib import Path

world = Path(os.environ["FAKE_WORLD"])
args = sys.argv[1:]
if args == ["--version"]:
    print("dfu-util 0.11")
    sys.exit(0)
with (world / "calls.log").open("a") as fh:
    fh.write(" ".join(args) + "\n")

mode = (world / "mode").read_text().strip()
scenario = (world / "scenario").read_text().strip()
LAYOUT = (world / "layout").read_text().strip()
USB_ID, PATH, SERIAL = "1234:abcd", "9-1", "FAKESERIAL01"


def out(text: str, end: str = "\n") -> None:
    sys.stdout.write(text + end)
    sys.stdout.flush()


def bar(label: str, upto: int = 100) -> None:
    for pct in range(0, upto + 1, 20):
        out(f"\r{label}\t[{'=' * (pct // 4):<25}] {pct:3d}% {pct * 100:12d} bytes", end="")
        time.sleep(0.002)


def option(flag: str) -> str:
    return args[args.index(flag) + 1]


out("dfu-util 0.11")
out("")

if "-l" in args:
    if mode != "dfu":
        sys.exit(0)
    if scenario == "perm":
        sys.stderr.write(f"dfu-util: Cannot open DFU device {USB_ID} found on devnum 7 (LIBUSB_ERROR_ACCESS)\n")
        sys.exit(0)
    out(f'Found DFU: [{USB_ID}] ver=0200, devnum=7, cfg=1, intf=0, path="{PATH}", alt=1, '
        f'name="@Option Bytes   /0x1FFF7800/01*048 e", serial="{SERIAL}"')
    out(f'Found DFU: [{USB_ID}] ver=0200, devnum=7, cfg=1, intf=0, path="{PATH}", alt=0, '
        f'name="{LAYOUT}", serial="{SERIAL}"')
    sys.exit(0)

if mode != "dfu" or option("-p") != PATH:
    sys.stderr.write("dfu-util: No DFU capable USB device available\n")
    sys.exit(74)

spec = option("-s")
leave = ":leave" in spec
address = int(spec.split(":")[0], 16)


def restart() -> None:
    """The bootloader starts whatever is at the address of this run. Only the start of the
    firmware (the lowest block) holds a vector table; anything else does not come back."""
    lowest = min(int(p.stem.split("_")[1], 16) for p in world.glob("flashed_*.bin"))
    if address != lowest:
        (world / "mode").write_text("crashed")
        return
    (world / "mode").write_text("normal")
    (world / "version").write_text((world / "next_version").read_text())
    (world / "revision").write_text((world / "next_revision").read_text())


def banner() -> None:
    out("Opening DFU capable USB device...")
    out(f"Device ID {USB_ID}")
    out("Device DFU version 011a")
    out("Claiming USB DFU Interface...")
    out("Setting Alternate Interface #0 ...")
    out("Determining device status...")
    out("DFU state(2) = dfuIDLE, status(0) = No error condition is present")
    out("DFU mode device DFU version 011a")
    out("Device returned transfer size 1024")
    out("DfuSe interface name: \"Internal Flash\"")


if "-D" in args:
    if scenario == "nostart":
        sys.stderr.write(f"dfu-util: Cannot open DFU device {USB_ID} found on devnum 7 (LIBUSB_ERROR_ACCESS)\n")
        sys.exit(74)
    out("dfu-util: Warning: Invalid DFU suffix signature")
    out("dfu-util: A valid DFU suffix will be required in a future dfu-util release")
    banner()
    data = Path(option("-D")).read_bytes()
    if ":mass-erase" in spec:
        out("Performing mass erase, this can take a moment")
        for old in world.glob("flashed_*.bin"):
            old.unlink()
        (world / "settings_erased").write_text("yes")
        if scenario == "mass_fail":
            sys.stderr.write('dfu-util: Error during special command "MASS_ERASE" get_status\n')
            sys.exit(74)
    out(f"Downloading element to address = 0x{address:08x}, size = {len(data)}")
    bar("Erase   ")
    out("")
    out("Erase    done.")
    if scenario == "hang":
        time.sleep(60)
    if scenario == "vanish":
        bar("Download", 40)
        out("")
        sys.stderr.write("dfu-util: Error during download\n")
        sys.exit(74)
    bar("Download")
    out("")
    if scenario != "exit0_silent":
        out("Download done.")
        out("File downloaded successfully")
    (world / f"flashed_{spec.split(':')[0]}.bin").write_bytes(data)
    if scenario == "odd_exit":
        sys.stderr.write("dfu-util: something unexpected\n")
        sys.exit(70)
    if leave:
        out("Submitting leave request...")
        if scenario != "noreset":
            restart()
        if scenario == "leave_error":
            sys.stderr.write("dfu-util: Error during download get_status\n")
            sys.exit(74)
    sys.exit(0)

if "-U" in args:
    banner()
    length = int(spec.split(":")[1])
    data = bytearray((world / f"flashed_{spec.split(':')[0]}.bin").read_bytes()[:length])
    if scenario == "badread":
        data[0] ^= 0xFF
    bar("Upload  ")
    out("")
    out("Upload done.")
    Path(option("-U")).write_bytes(bytes(data))
    if leave:
        out("Submitting leave request...")
        restart()
    sys.exit(0)

sys.exit(64)
