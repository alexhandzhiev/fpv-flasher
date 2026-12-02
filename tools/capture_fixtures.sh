#!/bin/sh
# Capture real dfu-util output from a flight controller, for use as test fixtures.
#
# Read-only: this lists the device and reads one page of flash back. It never writes.
# Put the flight controller in DFU mode first (hold BOOT while plugging in).
#
#   tools/capture_fixtures.sh            # as your user
#   SUDO=sudo tools/capture_fixtures.sh  # if you have no udev rule yet
set -u
out="$(dirname "$0")/../tests/fixtures/captured-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$out"

dfu-util --version >"$out/version.txt" 2>&1
${SUDO:-} dfu-util -l >"$out/list.txt" 2>&1
echo "exit status: $?" >>"$out/list.txt"

if ! grep -q "Found DFU" "$out/list.txt"; then
    echo "No DFU device was listed. See $out/list.txt"
    exit 1
fi

# The alternate interface with the flash layout, its start address and the USB path, all
# taken from the listing (nothing is assumed about the device).
line=$(grep "Found DFU" "$out/list.txt" | grep -m1 'name="@[^"]*Flash')
alt=$(printf '%s' "$line" | sed -n 's/.*alt=\([0-9]*\).*/\1/p')
path=$(printf '%s' "$line" | sed -n 's/.*path="\([^"]*\)".*/\1/p')
addr=$(printf '%s' "$line" | sed -n 's/.*name="@[^/]*\/\(0x[0-9A-Fa-f]*\)\/.*/\1/p')
if [ -z "$alt" ] || [ -z "$path" ] || [ -z "$addr" ]; then
    echo "Listed, but no flash layout could be read. See $out/list.txt"
    exit 1
fi

# Read 1 KiB back without leaving DFU mode: shows the real progress and status lines.
${SUDO:-} dfu-util -p "$path" -a "$alt" -s "$addr:1024" -U "$out/first-kib.bin" >"$out/upload.txt" 2>&1
echo "exit status: $?" >>"$out/upload.txt"
rm -f "$out/first-kib.bin"

echo "Captured to $out"
echo "The listing contains the device's USB serial number; remove it before sharing the files."
