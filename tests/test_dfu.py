from pathlib import Path

from fpv_flasher.dfu import DfuUtil, RunResult, parse_layout, parse_listing

# Output in the format printed by dfu-util 0.11. Replace with captures from real
# hardware when available (see README, "Tested without hardware").
LISTING = '''dfu-util 0.11

Copyright 2005-2009 Weston Schmidt, Harald Welte and OpenMoko Inc.

Found DFU: [0483:df11] ver=0200, devnum=26, cfg=1, intf=0, path="3-2", alt=2, name="@OTP Memory   /0x1FFF7000/01*01Ke", serial="3559333A3235"
Found DFU: [0483:df11] ver=0200, devnum=26, cfg=1, intf=0, path="3-2", alt=1, name="@Option Bytes   /0x1FFF7800/01*048 e/0x1FFFF800/01*048 e", serial="3559333A3235"
Found DFU: [0483:df11] ver=0200, devnum=26, cfg=1, intf=0, path="3-2", alt=0, name="@Internal Flash   /0x08000000/256*02Kg", serial="3559333A3235"
Found DFU: [2e3c:df11] ver=0200, devnum=30, cfg=1, intf=0, path="1-1.4", alt=0, name="@Internal Flash  /0x08000000/04*016Kg,01*064Kg,07*128Kg", serial="UNKNOWN"
Found Runtime: [05ac:8289] ver=0150, devnum=4, cfg=1, intf=3, path="1-5", alt=0, name="UNKNOWN", serial="UNKNOWN"
'''

TRANSFER_OK_LEAVE_ERROR = '''Opening DFU capable USB device...
Erase   	[=========================] 100%       462848 bytes
Erase    done.
Download	[=========================] 100%       462848 bytes
Download done.
File downloaded successfully
Submitting leave request...
dfu-util: Error during download get_status
'''


def test_layout_single_region():
    layout = parse_layout("@Internal Flash   /0x08000000/256*02Kg")
    assert layout.name == "Internal Flash"
    assert layout.flash_regions() == [(0x08000000, 512 * 1024)]
    assert layout.writable_span(0x08000000) == 512 * 1024
    assert layout.writable_span(0x08000000 + 1024) == 511 * 1024
    assert layout.page_size_at(0x08000000) == 2048


def test_layout_mixed_sector_sizes_other_mcu_family():
    layout = parse_layout("@Internal Flash  /0x08000000/04*016Kg,01*064Kg,07*128Kg")
    assert layout.flash_regions() == [(0x08000000, 1024 * 1024)]
    assert layout.page_size_at(0x08000000 + 64 * 1024) == 64 * 1024


def test_layout_megabyte_units_and_other_base():
    layout = parse_layout("@Flash /0x90000000/02*01Mg")
    assert layout.flash_regions() == [(0x90000000, 2 * 1024 * 1024)]


def test_option_bytes_are_not_a_flash_region():
    layout = parse_layout("@Option Bytes   /0x1FFF7800/01*048 e/0x1FFFF800/01*048 e")
    assert len(layout.segments) == 2
    assert layout.flash_regions() == []
    assert layout.writable_span(0x1FFF7800) == 0


def test_non_dfuse_names_have_no_layout():
    assert parse_layout("UNKNOWN") is None
    assert parse_layout("@Broken /0xZZ/1*1Kg") is None
    assert parse_layout("@NoSectors /0x08000000") is None


def test_listing():
    listing = parse_listing(LISTING)
    assert len(listing.alts) == 5
    flash = [a for a in listing.alts if a.path == "3-2" and a.alt == 0][0]
    assert (flash.vid, flash.pid, flash.serial, flash.kind) == ("0483", "df11", "3559333A3235", "DFU")
    assert flash.layout.name == "Internal Flash"
    other = [a for a in listing.alts if a.path == "1-1.4"][0]
    assert other.serial == "" and other.layout is not None
    runtime = [a for a in listing.alts if a.kind == "Runtime"][0]
    assert runtime.layout is None


def test_listing_permission_denied_is_distinct_from_absent():
    listing = parse_listing("dfu-util: Cannot open DFU device 0483:df11 found on devnum 26 (LIBUSB_ERROR_ACCESS)\n")
    assert listing.alts == []
    assert listing.cannot_open[0]["reason"] == "LIBUSB_ERROR_ACCESS"
    assert parse_listing("dfu-util 0.11\n").cannot_open == []


def test_commands_use_only_detected_values():
    alt = parse_listing(LISTING).alts[2]
    dfu = DfuUtil("/x/dfu-util")
    cmd = dfu.download_command(alt, 0x08000000, Path("/tmp/fw.bin"), leave=True, full_erase=False)
    assert cmd == ["/x/dfu-util", "-p", "3-2", "-S", "3559333A3235", "-a", "0", "-s", "0x08000000:leave", "-D", "/tmp/fw.bin"]
    cmd = dfu.download_command(alt, 0x08000000, Path("fw.bin"), leave=False, full_erase=True)
    assert cmd[8] == "0x08000000:mass-erase:force"
    assert not any(part.endswith(".hex") for part in cmd)


def test_no_serial_means_no_serial_argument():
    alt = parse_listing(LISTING).alts[3]
    cmd = DfuUtil("dfu-util").download_command(alt, 0x08000000, Path("fw.bin"), leave=True, full_erase=False)
    assert "-S" not in cmd and cmd[1:3] == ["-p", "1-1.4"]


def test_sudo_wraps_only_dfu_util():
    alt = parse_listing(LISTING).alts[2]
    cmd = DfuUtil("/usr/bin/dfu-util", sudo=True).upload_command(alt, 0x08000000, 1024, Path("out.bin"))
    assert cmd[:3] == ["sudo", "-n", "/usr/bin/dfu-util"]
    assert cmd[-4:] == ["-s", "0x08000000:1024", "-U", "out.bin"]


def test_leave_error_after_complete_transfer():
    run = RunResult([], 74, TRANSFER_OK_LEAVE_ERROR)
    assert run.transfer_complete and run.erase_done and run.write_started
    assert run.leave_status_error


def test_incomplete_transfer():
    run = RunResult([], 74, "Erase   \t[=====      ]  20%  1000 bytes\ndfu-util: Error during download\n")
    assert run.write_started and not run.transfer_complete and not run.leave_status_error
    assert run.last_error() == "Error during download"


def test_nothing_started():
    run = RunResult([], 74, "dfu-util: No DFU capable USB device available\n")
    assert not run.write_started and not run.transfer_complete


# --- running transfers: Ctrl-C guard and stall detection -------------------------
def _slow_script(tmp_path):
    import sys

    script = tmp_path / "slow"
    script.write_text(f"#!{sys.executable}\nimport sys, time\n"
                      "sys.stdout.write('Erase   \\t[=====     ]  20%  100 bytes\\r'); sys.stdout.flush()\n"
                      "time.sleep(30)\n")
    script.chmod(0o755)
    return str(script)


def test_one_ctrl_c_warns_two_abort(tmp_path):
    import os
    import signal
    import threading

    warned = []
    dfu = DfuUtil(_slow_script(tmp_path), stall_timeout=20, interrupt_window=5)
    for delay in (0.5, 1.0):
        threading.Timer(delay, os.kill, (os.getpid(), signal.SIGINT)).start()
    progress = []
    run = dfu.run([dfu.binary], lambda stage, pct: progress.append((stage, pct)), lambda: warned.append(1))
    assert warned == [1]          # first press only warns
    assert run.cancelled          # second press stops it
    assert run.write_started and not run.transfer_complete
    assert ("Erase", 20) in progress  # progress streamed before the process ended


def _alive(pid):
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_stall_is_detected_and_the_process_is_gone(tmp_path, monkeypatch):
    import subprocess

    started = []
    real = subprocess.Popen

    def spy(*args, **kwargs):
        proc = real(*args, **kwargs)
        started.append(proc.pid)
        return proc

    monkeypatch.setattr(subprocess, "Popen", spy)
    dfu = DfuUtil(_slow_script(tmp_path), stall_timeout=0.5)
    run = dfu.run([dfu.binary])
    assert run.stalled and not run.cancelled and not run.still_running
    assert started and not _alive(started[0])


def test_mass_erase_counts_as_started():
    run = RunResult([], 74, 'Performing mass erase, this can take a moment\n'
                            'dfu-util: Error during special command "MASS_ERASE" get_status\n')
    assert run.write_started and not run.download_started


def test_status_banner_is_not_the_error():
    text = ("DFU state(2) = dfuIDLE, status(0) = No error condition is present\n"
            "dfu-util: Last page at 0x0807ffff is not writeable\n")
    assert RunResult([], 74, text).last_error() == "Last page at 0x0807ffff is not writeable"
    only_banner = "DFU state(2) = dfuIDLE, status(0) = No error condition is present\nsomething odd\n"
    assert RunResult([], 1, only_banner).last_error() == "something odd"


def test_unexpected_exit_is_not_a_clean_exit():
    assert RunResult([], 0, "Download done.\nFile downloaded successfully\n").clean_exit
    assert RunResult([], 74, TRANSFER_OK_LEAVE_ERROR).clean_exit
    assert not RunResult([], 70, "Download done.\nFile downloaded successfully\n").clean_exit


def test_missing_program_is_a_result_not_a_crash(tmp_path):
    run = DfuUtil(str(tmp_path / "nope")).run([str(tmp_path / "nope")])
    assert run.returncode is None and not run.write_started
    assert "could not start" in run.last_error()


def test_problem_inside_the_tool_lets_the_transfer_finish(tmp_path):
    import sys

    script = tmp_path / "quick"
    script.write_text(f"#!{sys.executable}\nimport time\nprint('Erase    done.', flush=True)\ntime.sleep(0.6)\n"
                      "print('Download done.\\nFile downloaded successfully', flush=True)\n")
    script.chmod(0o755)
    dfu = DfuUtil(str(script))
    dfu.stall_timeout = "90"  # the kind of value a config file could once smuggle in
    run = dfu.run([str(script)])
    assert run.transfer_complete and run.returncode == 0 and not run.stalled


def _under_sudo(monkeypatch, tmp_path, sudo_works):
    """A transfer this user may not signal, as with sudo: only `sudo kill` can stop it."""
    import os
    import signal
    import subprocess

    def refuse(self, *args):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(subprocess.Popen, "terminate", refuse)
    monkeypatch.setattr(subprocess.Popen, "kill", refuse)
    asked = []

    def sudo_kill(*args):
        asked.append(args)
        if sudo_works:
            target = int(args[-1])
            (os.killpg if target < 0 else os.kill)(abs(target), signal.SIGKILL)

    monkeypatch.setattr(DfuUtil, "_sudo_kill", staticmethod(sudo_kill))
    dfu = DfuUtil(_slow_script(tmp_path), sudo=True, stall_timeout=0.4)
    dfu.stop_wait = dfu.kill_wait = 0.5
    return dfu, asked


def test_under_sudo_a_stalled_transfer_is_stopped_through_sudo(tmp_path, monkeypatch):
    dfu, asked = _under_sudo(monkeypatch, tmp_path, sudo_works=True)
    run = dfu.run([dfu.binary])
    assert run.stalled and not run.still_running
    assert asked and asked[0][0] == "-TERM"


def test_under_sudo_a_transfer_that_cannot_be_stopped_is_reported(tmp_path, monkeypatch):
    import os
    import signal
    import subprocess

    started = []
    real = subprocess.Popen.__init__

    def spy(self, *args, **kwargs):
        real(self, *args, **kwargs)
        started.append(self.pid)

    monkeypatch.setattr(subprocess.Popen, "__init__", spy)
    dfu, asked = _under_sudo(monkeypatch, tmp_path, sudo_works=False)
    try:
        run = dfu.run([dfu.binary])  # must return, not raise, and must say so
        assert run.stalled and run.still_running
        assert [a[0] for a in asked] == ["-TERM", "-KILL"]
    finally:
        for pid in started:
            os.kill(pid, signal.SIGKILL)
