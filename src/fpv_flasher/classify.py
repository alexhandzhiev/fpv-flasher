"""Deciding what may be claimed after a flash. Pure functions: no devices, no files."""

from __future__ import annotations

from enum import Enum

from .dfu import RunResult
from .firmware import FirmwareImage
from .messages import Rendered, render
from .msp import FcIdentity


class Outcome(str, Enum):
    FLASH_SUCCESS = "FLASH_SUCCESS"
    TRANSFER_COMPLETE_RESET_UNCONFIRMED = "TRANSFER_COMPLETE_RESET_UNCONFIRMED"
    FLASH_FAILED = "FLASH_FAILED"
    RESULT_UNCERTAIN = "RESULT_UNCERTAIN"
    # Written and restarted, but nothing shows the running firmware is the new one.
    WRITTEN_IDENTITY_UNVERIFIED = "WRITTEN_IDENTITY_UNVERIFIED"
    # Written and running, but a sensor the old firmware found is gone: wrong firmware for the board.
    WRITTEN_SENSOR_MISSING = "WRITTEN_SENSOR_MISSING"
    CANCELLED = "CANCELLED"
    # A dry run in which no check failed. Nothing was written.
    DRY_RUN_PASSED = "DRY_RUN_PASSED"

    @property
    def summary(self) -> str:
        return _SUMMARY[self.value]

    @property
    def level(self) -> str:
        """"good", "warning" or "bad": how a front end should present it."""
        if self in (Outcome.FLASH_SUCCESS, Outcome.DRY_RUN_PASSED):
            return "good"
        return "bad" if self is Outcome.FLASH_FAILED else "warning"

    @property
    def exit_code(self) -> int:
        """0 verified (or a passed dry run), 3 written but not fully verified, 1 otherwise."""
        if self in (Outcome.FLASH_SUCCESS, Outcome.DRY_RUN_PASSED):
            return 0
        written = (Outcome.TRANSFER_COMPLETE_RESET_UNCONFIRMED, Outcome.WRITTEN_IDENTITY_UNVERIFIED,
                   Outcome.WRITTEN_SENSOR_MISSING)
        return 3 if self in written else 1

    @property
    def needs_checklist(self) -> bool:
        """New firmware is, or may be, on the flight controller: it must be checked before flying."""
        return self in (Outcome.FLASH_SUCCESS, Outcome.TRANSFER_COMPLETE_RESET_UNCONFIRMED,
                        Outcome.RESULT_UNCERTAIN, Outcome.WRITTEN_IDENTITY_UNVERIFIED,
                        Outcome.WRITTEN_SENSOR_MISSING)


_SUMMARY = {
    "FLASH_SUCCESS": "Firmware written, and the flight controller restarted and reports it.",
    "TRANSFER_COMPLETE_RESET_UNCONFIRMED": "Firmware was written, but the restart could not be confirmed.",
    "FLASH_FAILED": "The flash failed.",
    "RESULT_UNCERTAIN": "The result is uncertain.",
    "WRITTEN_IDENTITY_UNVERIFIED": "Firmware was written and the flight controller restarted; "
                                   "that it runs the new firmware could not be confirmed.",
    "WRITTEN_SENSOR_MISSING": "Firmware was written and runs, but it no longer detects a sensor that worked "
                              "before. It is probably the wrong firmware for this board.",
    "CANCELLED": "Cancelled.",
    "DRY_RUN_PASSED": "Dry run finished: no check failed. Nothing was written to the flight controller.",
}


def version_matches(expected: str, reported: str) -> bool:
    return expected == reported or expected.startswith(reported + "-")


def judge_identity(image: FirmwareImage, before: FcIdentity | None, after: FcIdentity,
                   readback_matched: bool) -> tuple[str, str, list[Rendered]]:
    """Is the running firmware the one that was written? Returns (verdict, line, messages).

    Verdicts: "confirmed", "mismatch", or "unverified" when nothing tells the firmware now
    running apart from the one that was there before. Flashing the build that is already
    there is confirmed when the file is provably that build: then "the same as before" is
    exactly what a good flash gives.
    """
    shown = f"{after.firmware} on {after.board}"
    expected = image.name_version
    if expected and not version_matches(expected, after.version):
        return "mismatch", f"{shown}, expected version {expected}", [
            render("W_VERSION_MISMATCH", reported=after.firmware, expected=f"version {expected}")]
    if readback_matched:
        return "confirmed", f"{shown} (the flash contents were read back and match the file)", []
    revision = after.git_revision
    contents = b"".join(data for _, data in image.segments)
    in_file = len(revision) >= 7 and revision.encode("ascii", "ignore") in contents
    same_as_before = before is not None and (before.version, before.git_revision) == (after.version, revision)
    if before is None:
        if in_file:
            return "confirmed", f"{shown}, revision {revision} (that revision is in the firmware file)", []
        return "unverified", f"{shown} (what was there before is unknown, so there is nothing to compare)", []
    if same_as_before and same_build(image, before, after):
        return "confirmed", (f"{shown}, the same build as before, as expected: its build key "
                             f"{after.build_key[:8]}… is in the firmware file, and the board, build date and "
                             f"features are unchanged"), []
    if same_as_before:
        return "unverified", f"{shown} (the same version and revision as before the flash)", []
    if in_file:
        return "confirmed", f"{shown}, revision {revision} (changed, and that revision is in the firmware file)", []
    if expected:
        return "confirmed", f"{shown} (changed to the version in the file name)", []
    return "unverified", f"{shown} (changed, but the file does not say which version it is)", []


def is_installed_build(image: FirmwareImage, installed: FcIdentity | None) -> bool:
    """The file is the very build the flight controller runs: the build key it reports (its
    build service's name for the build) is in the file, and the file names no other version.
    Firmware that reports no build key cannot be recognised this way."""
    if installed is None or not installed.build_key:
        return False
    if image.name_version and not version_matches(image.name_version, installed.version):
        return False
    return installed.build_key.encode() in b"".join(data for _, data in image.segments)


def same_build(image: FirmwareImage, before: FcIdentity | None, after: FcIdentity) -> bool:
    """The file is the very build that was installed, and it is what runs now: the flight
    controller reports the same build key (its build service's name for the build), version,
    board, build date and features before and after, and that key is in the file.
    Firmware that reports no build key cannot be told apart this way."""
    if before is None:
        return False
    told = (lambda fc: (fc.build_key, fc.version, fc.git_revision, fc.board, fc.manufacturer, fc.build_date,
                        fc.build_options))
    return told(before) == told(after) and is_installed_build(image, after)


class Transfer(str, Enum):
    CONFIRMED = "confirmed"                  # dfu-util said so in words and ended as a good run ends
    UNCERTAIN = "uncertain"                  # exit says fine but the words are missing, or the reverse
    NOT_STARTED = "not started"              # failed before announcing any erase or write
    CANCELLED_UNTOUCHED = "cancelled early"  # stopped by the user before anything was changed
    CANCELLED = "cancelled"                  # stopped by the user after changes began
    STALLED = "stalled"
    ERASE_INTERRUPTED = "erase interrupted"  # a full-chip erase began and no write followed
    INTERRUPTED = "interrupted"              # failed part-way through erasing or writing


def classify_transfer(runs: list[RunResult], full_erase: bool) -> Transfer:
    """What the dfu-util runs of one flash add up to, in order.

    "Nothing was changed" (NOT_STARTED, CANCELLED_UNTOUCHED) is only concluded when no run
    got as far as announcing an erase or a write, and none may still be running.
    """
    last = runs[-1]
    touched = any(run.write_started or run.still_running for run in runs)
    if last.cancelled:
        return Transfer.CANCELLED if touched else Transfer.CANCELLED_UNTOUCHED
    if last.stalled:
        return Transfer.STALLED
    if not last.transfer_complete and last.returncode != 0:
        if not touched:
            return Transfer.NOT_STARTED
        if full_erase and not any(run.download_started for run in runs):
            return Transfer.ERASE_INTERRUPTED
        return Transfer.INTERRUPTED
    if all(run.transfer_complete and run.clean_exit for run in runs):
        return Transfer.CONFIRMED
    return Transfer.UNCERTAIN
